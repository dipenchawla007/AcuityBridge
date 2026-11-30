# AGENTS.md — AcuityBridge Safety & Escalation Orchestrator

Instructions and non-negotiable guardrails for coding agents working in this repository.

## 1. Mission & Domain Context

AcuityBridge is an open-source Python framework for **human-in-the-loop post-discharge safety and care-transition orchestration** across behavioral health programs, Certified Community Behavioral Health Clinics (CCBHCs), rural clinics, and veteran-serving organizations.

Its focus is closing between-visit oversight gaps (especially during the high-risk first 30–90 days post-discharge) via deterministic workflow flags, FDA-label-anchored medication monitoring checks, clinician escalation state machines, Decision Transparency Reports, and SHA-256 hash-chained audit logs.

## 2. Non-Negotiable Safety & Regulatory Invariants

1. **Synthetic Data Only — Zero Real PHI/PII:**
   - Never commit, generate, or log real participant names, dates of birth, SSNs, contact details, or Protected Health Information (PHI).
   - Use `Participant` (`participant_id`) and `RiskFlag` (`GREEN`, `YELLOW`, `ORANGE`, `RED`) — never frame outputs as clinical diagnoses, risk-stratification scores, or autonomous prescribing directives.
2. **Mandatory Human-in-the-Loop Gates:**
   - Every elevated flag (`YELLOW`, `ORANGE`, `RED`) requires licensed clinician review, acknowledgment, and non-empty resolution notes before automated interaction can resume.
   - Never bypass state transitions in `acuitybridge/escalation.py` (`DETECTED -> ALERT_SENT -> CLINICIAN_NOTIFIED -> ACKNOWLEDGED -> RESOLVED`).
3. **Deterministic Clinical Rules Only (No LLM Flagging):**
   - Medication, laboratory, and check-in workflow rules must be 100% deterministic, inspectable, and backed by structured evidence (pinned FDA DailyMed `set_id` citations, NLM RxNav/RxClass RxCUIs, and LOINC codes) so clinicians can independently verify the basis of every flag (aligned with 21st Century Cures Act § 520(o)(1)(E) Non-Device CDS principles).
   - Preserve clinical safety nuances such as the **Suboxone Section 5.3** note (do not categorically deny buprenorphine OUD treatment due to benzodiazepine co-prescribing; coordinate care instead).
4. **Multi-Tenant Isolation & Tamper-Evident Governance:**
   - All policies, cases, check-ins, wearables, post-discharge checks, and audit queries/exports must remain strictly scoped by `org_id`.
   - Every state change, policy update, signal/label check, and export must append an `AuditEntry` to the hash-chained `AuditLog`, and exports must apply `redact_phi_from_metadata()`.
5. **Preserve Disclaimers & Conservative Scope Notes:**
   - Keep explicit non-medical-device disclaimers and stub notices on notification/crisis/wearable interfaces. Never claim that local stubs transmit real SMS/emails or connect live emergency services.

## 3. Technical & Codebase Conventions

- **Python 3.9+ Compatibility:** CI tests Python `3.9`, `3.10`, `3.11`, and `3.12`. Inside Pydantic `BaseModel` subclasses, always use `Optional[T]` from `typing` rather than `T | None` so runtime field evaluation works on Python 3.9 without extra backport packages.
- **Minimal Dependencies:** Core library depends only on `pydantic>=2.0` and `pyyaml>=6.0`. Drug/evidence catalogs live offline in `acuitybridge/data/*.json` (refreshable via `scripts/build_drug_lists.py`, which filters out veterinary RxNav brand names).
- **Pilot Console Security:** Default bind host in `acuitybridge/console.py` must remain `127.0.0.1` (never `0.0.0.0`), with request body size caps, sliding-window rate limiting, security headers (`CSP`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`), and sanitized `500` responses.

## 4. Module Map

- `acuitybridge/models.py` — Core domain models (`Participant`, `CheckIn`, `BiomarkerReading`, `RiskFlag`, `EscalationState`, `Role`).
- `acuitybridge/config.py` — Multi-tenant `PartnerPolicy`, `EscalationThresholds`, `LabelCheckPolicy`, `PolicyRegistry`, and YAML loader.
- `acuitybridge/signal_evaluator.py` — Self-report check-in and wearable threshold evaluator.
- `acuitybridge/label_checks.py` — Offline FDA-label post-discharge checks (opioid+benzodiazepine, lithium, clozapine ANC, antidepressants `<25`) backed by `acuitybridge/data/drug_classes.json` and `acuitybridge/data/label_evidence.json`.
- `acuitybridge/escalation.py` — State-machine orchestrator enforcing clinician acknowledgment/resolution gates and automated-interaction suspension.
- `acuitybridge/audit.py` — Append-only SHA-256 hash-chained `AuditLog` and PHI redaction utilities.
- `acuitybridge/transparency_report.py` — Clinician-facing Decision Transparency Report builder.
- `acuitybridge/store.py` & `acuitybridge/console.py` — SQLite sandbox persistence and local HTTP Pilot Console (`acuitybridge/static/console.html`).

## 5. Verification Commands

Run all checks from the repository root (using `.venv` if present):

```bash
# Run full test suite with >=90% line coverage requirement
.venv/bin/pytest tests/ -v --cov=acuitybridge --cov-report=term-missing --cov-fail-under=90

# Run end-to-end synthetic workflow demo
PYTHONPATH=. .venv/bin/python examples/synthetic_scenario.py

# Run 22-case synthetic post-discharge FDA-label benchmark
PYTHONPATH=. .venv/bin/python examples/post_discharge_benchmark.py

# Start local sandbox pilot console (localhost only)
PYTHONPATH=. .venv/bin/python -m acuitybridge.console --host 127.0.0.1 --port 8741
```
