"""HTTP tests for the local pilot console."""

import json
import threading
from urllib import error, request

import pytest

from acuitybridge.config import PartnerPolicy
from acuitybridge.console import ApiError, PilotApp, RateLimiter, build_parser, serve
from acuitybridge.escalation import EscalationCase
from acuitybridge.models import EscalationState, RiskFlag
from acuitybridge.notifications import queue_clinician_notifications
from acuitybridge.sessions import (
    SANDBOX_CLINICIAN_ID,
    AuthenticationError,
    authenticate,
    sandbox_tokens,
)


ADMIN = "sandbox-admin"
CLINICIAN = "sandbox-clinician"
AUDITOR = "sandbox-auditor"
PARTICIPANT = "sandbox-participant"


@pytest.fixture
def client(tmp_path):
    app = PilotApp(tmp_path / "pilot.sqlite")
    server = serve(app, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"

    def call(method, path, token=None, body=None, raw=False):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = request.Request(base + path, data=data, method=method)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with request.urlopen(req) as response:
                payload = response.read()
                if raw:
                    return response.status, payload
                return response.status, json.loads(payload.decode("utf-8"))
        except error.HTTPError as exc:
            payload = exc.read()
            if raw:
                return exc.code, payload
            text = payload.decode("utf-8")
            return exc.code, json.loads(text) if text else {}

    yield call
    server.shutdown()
    server.server_close()
    app.close()


def _policy(org_id="clinic_test"):
    return {
        "org_id": org_id,
        "org_name": "Test Clinic",
        "notification_channels": ["dashboard", "sms", "email", "webhook"],
        "escalation_keyword_overrides": ["overdose"],
    }


def test_health_and_console_page(client):
    status, health = client("GET", "/api/health")
    assert status == 200
    assert health["status"] == "ok"
    assert "not a medical device" in health["disclaimer"]

    page_status, page = client("GET", "/", raw=True)
    text = page.decode("utf-8")
    assert page_status == 200
    assert "not a medical device" in text
    assert "sandbox-clinician" in text

    missing, body = client("GET", "/api/me")
    assert missing == 401
    assert "error" in body


def test_elevated_check_in_requires_clinician_resolution(client):
    created, policy = client("POST", "/api/policies", ADMIN, _policy())
    assert created == 201
    assert policy["org_id"] == "clinic_test"

    denied, _ = client(
        "POST",
        "/api/check-ins",
        CLINICIAN,
        {"org_id": "clinic_test", "distress_level": 9},
    )
    assert denied == 403

    green, quiet = client(
        "POST",
        "/api/check-ins",
        PARTICIPANT,
        {"org_id": "clinic_test", "distress_level": 1, "mood_score": 8, "sleep_quality": 8},
    )
    assert green == 201
    assert quiet["evaluation"]["flag"] == "GREEN"
    assert quiet["case"] is None

    status, elevated = client(
        "POST",
        "/api/check-ins",
        PARTICIPANT,
        {
            "org_id": "clinic_test",
            "distress_level": 9,
            "display_name": "Synthetic participant",
            "keyword_flags": ["overdose"],
        },
    )
    assert status == 201
    assert elevated["evaluation"]["flag"] == "RED"
    assert elevated["evaluation"]["requires_human_review"] is True
    assert elevated["case"]["state"] == "CLINICIAN_NOTIFIED"
    assert elevated["case"]["assigned_clinician_id"] == SANDBOX_CLINICIAN_ID
    channels = {item["channel"]: item for item in elevated["notifications"]}
    assert set(channels) == {"dashboard", "sms", "email", "webhook"}
    assert channels["sms"]["status"] == "recorded_stub"
    assert "No text message was sent" in channels["sms"]["detail"]

    participant_ack, _ = client(
        "POST",
        f"/api/cases/{elevated['case']['case_id']}/acknowledge",
        PARTICIPANT,
    )
    assert participant_ack == 403

    ack, acknowledged = client(
        "POST",
        f"/api/cases/{elevated['case']['case_id']}/acknowledge",
        CLINICIAN,
    )
    assert ack == 200
    assert acknowledged["state"] == "ACKNOWLEDGED"

    empty, _ = client(
        "POST",
        f"/api/cases/{elevated['case']['case_id']}/resolve",
        CLINICIAN,
        {"resolution_notes": "   "},
    )
    assert empty == 422

    resolved_status, resolved = client(
        "POST",
        f"/api/cases/{elevated['case']['case_id']}/resolve",
        CLINICIAN,
        {"resolution_notes": "Clinician reviewed the synthetic flag and closed the case."},
    )
    assert resolved_status == 200
    assert resolved["state"] == "RESOLVED"
    assert resolved["automated_interaction_suspended"] is False

    exported, bundle = client("GET", "/api/audit/export?org_id=clinic_test", AUDITOR)
    assert exported == 200
    assert bundle["export_metadata"]["chain_integrity"] == "VALID"
    assert bundle["export_metadata"]["org_id"] == "clinic_test"

    clinician_export, _ = client("GET", "/api/audit/export?org_id=clinic_test", CLINICIAN)
    assert clinician_export == 403


def test_admin_can_update_thresholds_and_invalid_scores_are_rejected(client):
    client("POST", "/api/policies", ADMIN, _policy())
    listed, policies = client("GET", "/api/policies", ADMIN)
    assert listed == 200
    current = policies["policies"][0]
    current["escalation_thresholds"]["yellow_min_distress"] = 2
    current["clinician_ack_sla_seconds"] = 120
    updated, saved = client("PUT", "/api/policies/clinic_test", ADMIN, current)
    assert updated == 200
    assert saved["clinician_ack_sla_seconds"] == 120
    assert saved["escalation_thresholds"]["yellow_min_distress"] == 2

    participant_view, summary = client("GET", "/api/policies", PARTICIPANT)
    assert participant_view == 200
    assert summary["detail"] == "summary"
    assert "crisis_resource_targets" not in summary["policies"][0]

    bad, error = client(
        "POST",
        "/api/check-ins",
        PARTICIPANT,
        {"org_id": "clinic_test", "distress_level": 11},
    )
    assert bad == 422
    assert "distress_level" in error["error"]


def test_notification_stub_does_not_claim_delivery():
    policy = PartnerPolicy(
        org_id="clinic_test",
        org_name="Test Clinic",
        notification_channels=["sms", "webhook"],
    )
    case = EscalationCase(
        participant_id="participant-1",
        org_id="clinic_test",
        flag_level=RiskFlag.YELLOW,
        state=EscalationState.CLINICIAN_NOTIFIED,
    )
    receipts = queue_clinician_notifications(policy, case, SANDBOX_CLINICIAN_ID)
    assert [item.channel for item in receipts] == ["sms", "webhook"]
    assert all(item.status == "recorded_stub" for item in receipts)
    assert all("No " in item.detail or "No outbound" in item.detail for item in receipts)


def test_wearable_route_rejects_clinicians_and_accepts_participants(client):
    client("POST", "/api/policies", ADMIN, _policy())
    denied, _ = client(
        "POST",
        "/api/wearables",
        CLINICIAN,
        {
            "source": "fitbit",
            "org_id": "clinic_test",
            "samples": [{"type": "hrv", "value": 16}],
        },
    )
    assert denied == 403

    status, body = client(
        "POST",
        "/api/wearables",
        PARTICIPANT,
        {
            "source": "fitbit",
            "org_id": "clinic_test",
            "samples": [{"type": "hrv", "value": 16}],
        },
    )
    assert status == 201
    assert body["evaluation"]["flag"] == "ORANGE"
    assert body["readings"][0]["metric_name"] == "heart_rate_variability"
    assert body["readings"][0]["unit"] == "ms"

    listed, readings = client("GET", "/api/wearables?org_id=clinic_test", CLINICIAN)
    assert listed == 200
    assert readings["readings"][0]["value"] == 16


def test_unknown_token_is_rejected():
    with pytest.raises(AuthenticationError):
        authenticate("Bearer not-a-sandbox-token")
    with pytest.raises(AuthenticationError):
        authenticate(None)
    tokens = sandbox_tokens()
    assert tokens["Sandbox Clinician"] == "sandbox-clinician"


def test_cli_defaults_to_localhost_and_rate_limiter_enforces_budget():
    args = build_parser().parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 8741
    assert args.rate_limit == 120

    limiter = RateLimiter(max_requests=2, window_seconds=60.0)
    limiter.check("127.0.0.1")
    limiter.check("127.0.0.1")
    with pytest.raises(ApiError) as exc_info:
        limiter.check("127.0.0.1")
    assert exc_info.value.status == 429
    assert "Retry-After" in exc_info.value.headers

    # Disabled limiter (<= 0) never blocks.
    disabled = RateLimiter(max_requests=0)
    for _ in range(5):
        disabled.check("127.0.0.1")


def test_security_headers_validation_and_rate_limit_http(tmp_path):
    app = PilotApp(tmp_path / "hardened.sqlite", rate_limit_per_minute=6)
    server = serve(app, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"

    try:
        # 1. Security headers present on /api/health
        with request.urlopen(base + "/api/health") as resp:
            assert resp.status == 200
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("X-Frame-Options") == "DENY"
            assert resp.headers.get("Referrer-Policy") == "no-referrer"
            assert "frame-ancestors 'none'" in (resp.headers.get("Content-Security-Policy") or "")

        # 2. Favicon returns 204
        with request.urlopen(base + "/favicon.ico") as resp:
            assert resp.status == 204

        # 3. Unknown route returns 404
        req_404 = request.Request(base + "/api/does-not-exist", method="GET")
        req_404.add_header("Authorization", f"Bearer {ADMIN}")
        with pytest.raises(error.HTTPError) as err_404:
            request.urlopen(req_404)
        assert err_404.value.code == 404

        # 4. Wrong Content-Type returns 415
        req_415 = request.Request(
            base + "/api/policies",
            data=b"plain text",
            method="POST",
            headers={"Authorization": f"Bearer {ADMIN}", "Content-Type": "text/plain"},
        )
        with pytest.raises(error.HTTPError) as err_415:
            request.urlopen(req_415)
        assert err_415.value.code == 415

        # 5. Non-object JSON returns 400
        req_arr = request.Request(
            base + "/api/policies",
            data=b"[1, 2, 3]",
            method="POST",
            headers={"Authorization": f"Bearer {ADMIN}", "Content-Type": "application/json"},
        )
        with pytest.raises(error.HTTPError) as err_arr:
            request.urlopen(req_arr)
        assert err_arr.value.code == 400

        # 6. Oversized payload returns 413
        big_body = b"{" + b" " * (70 * 1024) + b"}"
        req_big = request.Request(
            base + "/api/policies",
            data=big_body,
            method="POST",
            headers={"Authorization": f"Bearer {ADMIN}", "Content-Type": "application/json"},
        )
        with pytest.raises(error.HTTPError) as err_big:
            request.urlopen(req_big)
        assert err_big.value.code == 413

        # 7. Seventh request exceeds rate_limit_per_minute=6 -> 429 + Retry-After
        with pytest.raises(error.HTTPError) as err_429:
            request.urlopen(base + "/api/health")
        assert err_429.value.code == 429
        assert err_429.value.headers.get("Retry-After") is not None
    finally:
        server.shutdown()
        server.server_close()
        app.close()


def test_pilot_app_error_paths_and_unknown_notification_channel(tmp_path):
    app = PilotApp(tmp_path / "errors.sqlite")
    try:
        admin = authenticate(f"Bearer {ADMIN}")
        clinician = authenticate(f"Bearer {CLINICIAN}")
        participant = authenticate(f"Bearer {PARTICIPANT}")

        app.create_policy(admin, _policy("org_one"))
        with pytest.raises(ApiError) as dup:
            app.create_policy(admin, _policy("org_one"))
        assert dup.value.status == 409

        with pytest.raises(ApiError) as mismatch:
            app.update_policy(admin, "wrong_org", _policy("org_one"))
        assert mismatch.value.status == 400

        with pytest.raises(ApiError) as missing_org:
            app.list_cases(clinician, "missing_org")
        assert missing_org.value.status == 404

        with pytest.raises(ApiError) as empty_org:
            app.list_cases(clinician, "")
        assert empty_org.value.status == 400

        res = app.submit_check_in(
            participant,
            {
                "org_id": "org_one",
                "distress_level": 8.5,
                "heart_rate_variability": 18.0,
                "sleep_hours": 2.5,
            },
        )
        case_id = res["case"]["case_id"]
        listed_ci = app.list_check_ins(clinician, "org_one")
        assert len(listed_ci["check_ins"]) == 1
        report = app.get_report(clinician, case_id)
        assert report["case_id"] == case_id

        # Custom/unknown notification channel still records safely as stub.
        custom_policy = PartnerPolicy(
            org_id="org_custom",
            org_name="Custom Pager Org",
            notification_channels=["pagerduty_stub"],
        )
        stub_case = EscalationCase(
            participant_id="p-custom",
            org_id="org_custom",
            flag_level=RiskFlag.ORANGE,
            state=EscalationState.CLINICIAN_NOTIFIED,
        )
        receipts = queue_clinician_notifications(custom_policy, stub_case, SANDBOX_CLINICIAN_ID)
        assert receipts[0].channel == "pagerduty_stub"
        assert "Nothing was sent" in receipts[0].detail
    finally:
        app.close()
