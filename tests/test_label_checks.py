"""Tests for FDA-label-based post-discharge workflow checks and synthetic test set."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import error, request

import pytest
from pydantic import ValidationError

from acuitybridge.audit import AuditEntry, AuditEventType, AuditLog
from acuitybridge.config import (
    DEFAULT_POLICY,
    LabelCheckPolicy,
    PartnerPolicy,
    PolicyRegistry,
    load_policies_from_yaml,
)
from acuitybridge.console import PilotApp, serve
from acuitybridge.escalation import EscalationOrchestrator
from acuitybridge.label_checks import (
    ClozapineSchedule,
    DRUG_CLASSES_PATH,
    LabRecord,
    LabType,
    MedicationClass,
    MedicationRecord,
    MedicationStatus,
    PostDischargeContext,
    default_drug_catalog,
    evaluate_post_discharge,
    load_post_discharge_cases,
    resolve_medication_class,
)
from acuitybridge.models import BiomarkerReading, CheckIn, EscalationState, Participant, RiskFlag
from acuitybridge.transparency_report import generate_transparency_report


REPO_ROOT = Path(__file__).resolve().parents[1]
CASES_PATH = REPO_ROOT / "examples" / "synthetic_post_discharge_cases.yaml"
POLICIES_PATH = REPO_ROOT / "examples" / "partner_policies.yaml"

ALL_SYNTHETIC_CASES = load_post_discharge_cases(CASES_PATH)


# ---------------------------------------------------------------------------
# 1. Drug-class normalization
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Oxycodone HCl 5 mg", MedicationClass.OPIOID),
        ("Percocet 5/325", MedicationClass.OPIOID),
        ("Suboxone 8/2 mg", MedicationClass.OPIOID),
        ("Lorazepam 1 mg", MedicationClass.BENZODIAZEPINE),
        ("Xanax XR 0.5mg", MedicationClass.BENZODIAZEPINE),
        ("Lithium Carbonate ER 300 mg", MedicationClass.LITHIUM),
        ("Lithobid", MedicationClass.LITHIUM),
        ("Clozapine 100 mg", MedicationClass.CLOZAPINE),
        ("Clozaril 150mg", MedicationClass.CLOZAPINE),
        ("Sertraline 50 mg", MedicationClass.ANTIDEPRESSANT),
        ("Prozac 20 mg", MedicationClass.ANTIDEPRESSANT),
        ("Wellbutrin XL 150 mg", MedicationClass.ANTIDEPRESSANT),
        ("Ibuprofen 400 mg", MedicationClass.OTHER),
        ("Metformin 500 mg", MedicationClass.OTHER),
    ],
)
def test_resolve_medication_class(name: str, expected: MedicationClass):
    assert resolve_medication_class(name) == expected


def test_explicit_drug_class_override():
    med = MedicationRecord(
        name="Investigational Synthetic Compound X",
        drug_class=MedicationClass.OPIOID,
    )
    assert med.resolved_class() == MedicationClass.OPIOID


def test_rxnav_catalog_provenance_rxcui_whole_word_and_vet_exclusions():
    raw = json.loads(DRUG_CLASSES_PATH.read_text(encoding="utf-8"))
    counts = {cls: len(items) for cls, items in raw["classes"].items()}
    assert counts == {
        "opioid": 31,
        "benzodiazepine": 30,
        "antidepressant": 53,
        "lithium": 1,
        "clozapine": 1,
    }

    # Whole-word token matching ensures hydromorphone never matches morphine.
    catalog = default_drug_catalog()
    assert catalog.ingredients_for_class("Hydromorphone 2 mg tablet", MedicationClass.OPIOID) == {
        "hydromorphone"
    }

    # RxCUI lookup works even when product text is generic/unlabeled.
    assert resolve_medication_class("Unlabeled inpatient unit-dose", rxcui="2626") == MedicationClass.CLOZAPINE
    assert resolve_medication_class("Unlabeled MOUD film", rxcui="1819") == MedicationClass.OPIOID

    # Veterinary-only RxNav brand names are excluded.
    for vet_brand in ("Simbadol", "Zorbium", "Torbugesic", "Clomicalm", "RECONCILE", "Mirataz"):
        assert resolve_medication_class(vet_brand) == MedicationClass.OTHER


def test_loinc_lab_resolution_and_suboxone_section_5_3_note():
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    # LOINC-only labs resolve to canonical LabType values cleanly.
    lithium_lab = LabRecord(loinc="14334-7", value=0.8, unit="mmol/L", collected_at=now - timedelta(days=2))
    anc_lab = LabRecord(loinc="751-8", value=2100, unit="/uL", collected_at=now - timedelta(days=2))
    renal_lab = LabRecord(loinc="2160-0", value=0.9, unit="mg/dL", collected_at=now - timedelta(days=5))
    tsh_lab = LabRecord(loinc="3016-3", value=2.1, unit="mIU/L", collected_at=now - timedelta(days=5))
    assert lithium_lab.lab_type == LabType.SERUM_LITHIUM
    assert anc_lab.lab_type == LabType.ANC
    assert renal_lab.lab_type == LabType.CREATININE_EGFR
    assert tsh_lab.lab_type == LabType.TSH

    with pytest.raises(ValidationError):
        LabRecord(loinc="99999-9", value=1.0, collected_at=now)

    # Buprenorphine + benzodiazepine attaches Suboxone Section 5.3 OUD clinical note & DailyMed link.
    bup_ctx = PostDischargeContext(
        participant_id="syn-bup-53",
        org_id="default",
        age_years=36,
        discharged_at=now - timedelta(days=2),
        as_of=now,
        medications=[
            MedicationRecord(name="Suboxone 8-2 mg sublingual film"),
            MedicationRecord(name="Lorazepam 1 mg tablet"),
        ],
    )
    bup_res = evaluate_post_discharge(bup_ctx, DEFAULT_POLICY)
    assert bup_res.flag == RiskFlag.ORANGE
    finding = bup_res.findings[0]
    assert finding.clinical_note is not None
    assert "not be categorically denied" in finding.clinical_note
    assert any("8a5edcf9-828c-4f97-b671-268ab13a8ecd" in src.url for src in finding.sources)
    assert "buprenorphine_oud_note" in finding.evidence

    # Non-buprenorphine opioid + benzodiazepine carries DailyMed citations without the OUD note.
    oxy_ctx = bup_ctx.model_copy(
        update={
            "medications": [
                MedicationRecord(name="Oxycodone 5 mg tablet"),
                MedicationRecord(name="Lorazepam 1 mg tablet"),
            ]
        }
    )
    oxy_res = evaluate_post_discharge(oxy_ctx, DEFAULT_POLICY)
    assert oxy_res.findings[0].clinical_note is None
    assert len(oxy_res.findings[0].sources) == 2


# ---------------------------------------------------------------------------
# 2. Synthetic post-discharge test set (all 22 scenarios)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case", ALL_SYNTHETIC_CASES, ids=lambda c: c.scenario_id)
def test_synthetic_post_discharge_dataset(case):
    registry = PolicyRegistry()
    for policy in load_policies_from_yaml(POLICIES_PATH):
        registry.register(policy)

    policy = registry.get(case.context.org_id)
    result = evaluate_post_discharge(case.context, policy)
    actual_rule_ids = [finding.rule_id for finding in result.findings]

    assert result.flag == case.expected_flag, (
        f"{case.scenario_id} expected {case.expected_flag.value}, got {result.flag.value}: "
        f"{result.reasons}"
    )
    assert result.requires_human_review is case.expected_requires_human_review
    assert set(actual_rule_ids) == set(case.expected_rule_ids), (
        f"{case.scenario_id} expected rules {case.expected_rule_ids}, got {actual_rule_ids}"
    )

    for finding in result.findings:
        assert finding.label_reference
        assert finding.recommended_workflow_action
        assert finding.evidence


def test_synthetic_dataset_covers_all_four_categories_and_controls():
    categories = {case.category for case in ALL_SYNTHETIC_CASES}
    assert {
        "opioid_benzodiazepine",
        "lithium_monitoring",
        "clozapine_monitoring",
        "antidepressant_under_25",
        "multi_rule",
    }.issubset(categories)
    green_controls = [case for case in ALL_SYNTHETIC_CASES if case.expected_flag == RiskFlag.GREEN]
    elevated = [case for case in ALL_SYNTHETIC_CASES if case.expected_flag != RiskFlag.GREEN]
    assert len(green_controls) >= 5
    assert len(elevated) >= 15


# ---------------------------------------------------------------------------
# 3. Rule-specific edge cases and boundaries
# ---------------------------------------------------------------------------

def test_lithium_maintenance_window_and_post_dose_change():
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    # Discharged 60 days ago -> maintenance 90-day window applies.
    maintenance_ctx = PostDischargeContext(
        participant_id="syn-li-maint",
        org_id="default",
        age_years=40,
        discharged_at=now - timedelta(days=60),
        as_of=now,
        medications=[MedicationRecord(name="Lithium Carbonate 600 mg")],
        labs=[
            LabRecord(lab_type=LabType.SERUM_LITHIUM, value=0.8, unit="mEq/L", collected_at=now - timedelta(days=45)),
            LabRecord(lab_type=LabType.CREATININE_EGFR, value=90.0, unit="mL/min", collected_at=now - timedelta(days=60)),
            LabRecord(lab_type=LabType.TSH, value=2.0, unit="mIU/L", collected_at=now - timedelta(days=60)),
        ],
    )
    maint_res = evaluate_post_discharge(maintenance_ctx, DEFAULT_POLICY)
    assert maint_res.flag == RiskFlag.GREEN

    # Dose change 10 days ago with lab drawn 12 days ago (before dose change) -> overdue.
    dose_change_ctx = maintenance_ctx.model_copy(
        update={
            "medications": [
                MedicationRecord(
                    name="Lithium Carbonate 900 mg",
                    last_dose_change_at=now - timedelta(days=10),
                )
            ],
            "labs": [
                LabRecord(lab_type=LabType.SERUM_LITHIUM, value=0.8, unit="mEq/L", collected_at=now - timedelta(days=12)),
                LabRecord(lab_type=LabType.CREATININE_EGFR, value=90.0, unit="mL/min", collected_at=now - timedelta(days=30)),
                LabRecord(lab_type=LabType.TSH, value=2.0, unit="mIU/L", collected_at=now - timedelta(days=30)),
            ],
        }
    )
    change_res = evaluate_post_discharge(dose_change_ctx, DEFAULT_POLICY)
    assert change_res.flag == RiskFlag.ORANGE
    assert any(f.rule_id == "LITHIUM_LAB_OVERDUE" for f in change_res.findings)


def test_clozapine_biweekly_and_ben_thresholds():
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    # Biweekly at exact day 14 -> GREEN
    ctx_ok = PostDischargeContext(
        participant_id="syn-cl-biw",
        org_id="default",
        age_years=35,
        discharged_at=now - timedelta(days=20),
        as_of=now,
        medications=[
            MedicationRecord(
                name="Clozapine 150 mg",
                clozapine_schedule=ClozapineSchedule.BIWEEKLY,
            )
        ],
        labs=[LabRecord(lab_type=LabType.ANC, value=2100, unit="/uL", collected_at=now - timedelta(days=14))],
    )
    assert evaluate_post_discharge(ctx_ok, DEFAULT_POLICY).flag == RiskFlag.GREEN

    # Biweekly at day 15 -> ORANGE overdue
    ctx_late = ctx_ok.model_copy(
        update={
            "labs": [
                LabRecord(lab_type=LabType.ANC, value=2100, unit="/uL", collected_at=now - timedelta(days=15))
            ]
        }
    )
    late_res = evaluate_post_discharge(ctx_late, DEFAULT_POLICY)
    assert late_res.flag == RiskFlag.ORANGE
    assert [f.rule_id for f in late_res.findings] == ["CLOZAPINE_ANC_OVERDUE"]

    # BEN low (800 /uL -> ORANGE) and BEN urgent (450 /uL -> RED)
    ctx_ben_low = ctx_ok.model_copy(
        update={
            "ben_status": True,
            "labs": [LabRecord(lab_type=LabType.ANC, value=800, unit="/uL", collected_at=now - timedelta(days=2))],
        }
    )
    ben_low_res = evaluate_post_discharge(ctx_ben_low, DEFAULT_POLICY)
    assert ben_low_res.flag == RiskFlag.ORANGE
    assert [f.rule_id for f in ben_low_res.findings] == ["CLOZAPINE_ANC_LOW"]

    ctx_ben_urgent = ctx_ben_low.model_copy(
        update={
            "labs": [LabRecord(lab_type=LabType.ANC, value=450, unit="/uL", collected_at=now - timedelta(days=2))],
        }
    )
    ben_urgent_res = evaluate_post_discharge(ctx_ben_urgent, DEFAULT_POLICY)
    assert ben_urgent_res.flag == RiskFlag.RED
    assert [f.rule_id for f in ben_urgent_res.findings] == ["CLOZAPINE_ANC_URGENT"]


def test_antidepressant_under_25_outside_window_and_dose_change():
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    # Age 22, discharged 60 days ago, no recent dose change, calm check-in -> GREEN
    stable_ctx = PostDischargeContext(
        participant_id="syn-ad-stable",
        org_id="default",
        age_years=22,
        discharged_at=now - timedelta(days=60),
        as_of=now,
        medications=[
            MedicationRecord(
                name="Sertraline 50 mg",
                started_at=now - timedelta(days=120),
            )
        ],
        check_in=CheckIn(participant_id="syn-ad-stable", org_id="default", distress_level=2.0),
    )
    assert evaluate_post_discharge(stable_ctx, DEFAULT_POLICY).flag == RiskFlag.GREEN

    # Recent dose change 5 days ago re-enters the 30-day high-attention window -> YELLOW
    dose_changed = stable_ctx.model_copy(
        update={
            "medications": [
                MedicationRecord(
                    name="Sertraline 100 mg",
                    started_at=now - timedelta(days=120),
                    last_dose_change_at=now - timedelta(days=5),
                )
            ]
        }
    )
    dose_res = evaluate_post_discharge(dose_changed, DEFAULT_POLICY)
    assert dose_res.flag == RiskFlag.YELLOW
    assert [f.rule_id for f in dose_res.findings] == ["ANTIDEPRESSANT_UNDER_25_MONITORING"]

    # High distress (>= 6.5) for age < 25 outside window still triggers RED
    distressed = stable_ctx.model_copy(
        update={
            "check_in": CheckIn(participant_id="syn-ad-stable", org_id="default", distress_level=6.5)
        }
    )
    distressed_res = evaluate_post_discharge(distressed, DEFAULT_POLICY)
    assert distressed_res.flag == RiskFlag.RED
    assert [f.rule_id for f in distressed_res.findings] == ["ANTIDEPRESSANT_UNDER_25_ELEVATED_DISTRESS"]


def test_biomarkers_still_escalate_when_medications_are_green():
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    ctx = PostDischargeContext(
        participant_id="syn-bio-01",
        org_id="default",
        age_years=40,
        discharged_at=now - timedelta(days=3),
        as_of=now,
        medications=[MedicationRecord(name="Metformin 500 mg")],
        biomarker_readings=[
            BiomarkerReading(
                participant_id="syn-bio-01",
                org_id="default",
                metric_name="heart_rate_variability",
                value=15.0,
                unit="ms",
            )
        ],
    )
    res = evaluate_post_discharge(ctx, DEFAULT_POLICY)
    assert res.flag == RiskFlag.ORANGE
    assert res.findings == []
    assert res.requires_human_review is True


# ---------------------------------------------------------------------------
# 4. Partner policy customization & validation
# ---------------------------------------------------------------------------

def test_partner_policy_can_customize_or_disable_label_checks():
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    ctx = PostDischargeContext(
        participant_id="syn-pol-01",
        org_id="strict_org",
        age_years=45,
        discharged_at=now - timedelta(days=2),
        as_of=now,
        medications=[
            MedicationRecord(name="Oxycodone 5 mg"),
            MedicationRecord(name="Lorazepam 1 mg"),
        ],
    )

    strict_policy = PartnerPolicy(
        org_id="strict_org",
        org_name="Strict Clinic",
        label_check_policy=LabelCheckPolicy(opioid_benzo_flag=RiskFlag.RED),
    )
    assert evaluate_post_discharge(ctx, strict_policy).flag == RiskFlag.RED

    disabled_policy = PartnerPolicy(
        org_id="strict_org",
        org_name="Disabled Label Checks Clinic",
        label_check_policy=LabelCheckPolicy(enabled=False),
    )
    assert evaluate_post_discharge(ctx, disabled_policy).flag == RiskFlag.GREEN


def test_label_check_policy_validators_reject_inverted_thresholds():
    with pytest.raises(ValidationError):
        LabelCheckPolicy(lithium_caution_min_meq_l=1.6, lithium_critical_min_meq_l=1.2)
    with pytest.raises(ValidationError):
        LabelCheckPolicy(clozapine_anc_review_threshold=1000, clozapine_anc_urgent_threshold=1500)
    with pytest.raises(ValidationError):
        LabelCheckPolicy(clozapine_ben_anc_review_threshold=500, clozapine_ben_anc_urgent_threshold=900)
    with pytest.raises(ValidationError):
        LabelCheckPolicy(antidepressant_under_25_distress_orange=7.0, antidepressant_under_25_distress_red=5.0)


# ---------------------------------------------------------------------------
# 5. End-to-end orchestrator + transparency report + audit chain
# ---------------------------------------------------------------------------

def test_end_to_end_orchestrator_and_audit_chain_over_synthetic_set():
    registry = PolicyRegistry()
    for policy in load_policies_from_yaml(POLICIES_PATH):
        registry.register(policy)

    audit = AuditLog()
    orchestrator = EscalationOrchestrator(audit)

    opened = 0
    for item in ALL_SYNTHETIC_CASES:
        policy = registry.get(item.context.org_id)
        result = evaluate_post_discharge(item.context, policy)
        audit.append(
            AuditEntry(
                org_id=policy.org_id,
                actor_id="test.runner",
                actor_role="SYSTEM",
                event_type=AuditEventType.LABEL_CHECK_EVALUATED,
                target_entity=item.context.participant_id,
                metadata={"scenario_id": item.scenario_id, "flag": result.flag.value},
            )
        )
        if result.requires_human_review:
            opened += 1
            participant = Participant(
                participant_id=item.context.participant_id,
                org_id=policy.org_id,
                display_name=item.context.display_name,
            )
            case = orchestrator.open_case(participant, result.flag, result.reasons, policy)
            assert case.automated_interaction_suspended is True
            case = orchestrator.send_alert(case)
            case = orchestrator.notify_clinician(case, "clinician.review")
            case = orchestrator.acknowledge(case, "clinician.review")
            case = orchestrator.resolve(
                case,
                "clinician.review",
                f"Clinician reviewed {item.scenario_id} findings.",
            )
            assert case.state == EscalationState.RESOLVED
            report = generate_transparency_report(case, result.reasons)
            report_dict = report.to_dict()
            for finding in result.findings:
                assert any(finding.rule_id in line for line in report_dict["reasoning_chain"])

    assert opened > 0
    valid, broken_at = audit.verify_chain()
    assert valid is True
    assert broken_at is None


# ---------------------------------------------------------------------------
# 6. Pilot console HTTP API + SQLite persistence + RBAC
# ---------------------------------------------------------------------------

def test_pilot_console_post_discharge_endpoints_and_persistence(tmp_path):
    db_path = tmp_path / "pilot_pd.sqlite"
    app = PilotApp(db_path, POLICIES_PATH)
    server = serve(app, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"

    def call(method, path, token, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = request.Request(base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        # Samples endpoint returns all 22 synthetic cases
        s_status, samples = call("GET", "/api/post-discharge-checks/samples", "sandbox-clinician")
        assert s_status == 200
        assert len(samples["cases"]) == len(ALL_SYNTHETIC_CASES)

        # Auditor cannot submit a post-discharge check (read-only role)
        elevated_payload = samples["cases"][0]["context"]
        denied, _ = call("POST", "/api/post-discharge-checks", "sandbox-auditor", elevated_payload)
        assert denied == 403

        # Clinician submits an opioid + benzodiazepine check -> opens escalation case
        created, result = call(
            "POST", "/api/post-discharge-checks", "sandbox-clinician", elevated_payload
        )
        assert created == 201
        assert result["evaluation"]["flag"] == "ORANGE"
        assert result["evaluation"]["requires_human_review"] is True
        assert result["case"] is not None
        assert result["case"]["state"] == "CLINICIAN_NOTIFIED"
        assert "not clinical diagnoses" in result["disclaimer"]

        # Negative control stays GREEN and opens no case
        green_case = next(c for c in samples["cases"] if c["expected_flag"] == "GREEN")
        ok_status, green_res = call(
            "POST", "/api/post-discharge-checks", "sandbox-participant", green_case["context"]
        )
        assert ok_status == 201
        assert green_res["evaluation"]["flag"] == "GREEN"
        assert green_res["case"] is None

        # List checks returns both runs
        list_status, listed = call(
            "GET", "/api/post-discharge-checks?org_id=clinic_alpha", "sandbox-auditor"
        )
        assert list_status == 200
        assert len(listed["checks"]) == 2

        # Audit export verifies hash chain integrity
        exp_status, export_bundle = call(
            "GET", "/api/audit/export?org_id=clinic_alpha", "sandbox-auditor"
        )
        assert exp_status == 200
        assert export_bundle["export_metadata"]["chain_integrity"] == "VALID"
    finally:
        server.shutdown()
        server.server_close()
        app.close()

    # Re-open SQLite DB to verify persistence & audit chain reload
    reopened = PilotApp(db_path)
    try:
        persisted = reopened.post_discharge.list("clinic_alpha")
        assert len(persisted) == 2
        valid, broken_at = reopened.audit.verify_chain()
        assert valid is True
        assert broken_at is None
    finally:
        reopened.close()
