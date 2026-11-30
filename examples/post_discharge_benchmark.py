"""
Synthetic Post-Discharge Label-Check Benchmark & Walkthrough.

Loads ``examples/synthetic_post_discharge_cases.yaml`` and evaluates every
synthetic scenario through:
  1. FDA-label-based workflow checks (opioid + benzodiazepine, lithium,
     clozapine ANC, antidepressants under age 25)
  2. Hash-chained append-only AuditLog
  3. EscalationOrchestrator human-in-the-loop gate (auto-opens cases for
     elevated flags and verifies clinician acknowledgment + resolution)
  4. Decision Transparency Report generation

Run from the repository root::

    python examples/post_discharge_benchmark.py

DISCLAIMER: All data is strictly synthetic. Outputs are policy-driven
workflow flags for clinician review, not clinical diagnoses or prescribing advice.
"""

from __future__ import annotations

import sys
from pathlib import Path

from acuitybridge.audit import AuditEntry, AuditEventType, AuditLog
from acuitybridge.config import PolicyRegistry, load_policies_from_yaml
from acuitybridge.escalation import EscalationOrchestrator
from acuitybridge.label_checks import evaluate_post_discharge, load_post_discharge_cases
from acuitybridge.models import Participant
from acuitybridge.transparency_report import generate_transparency_report


def run_benchmark() -> int:
    root = Path(__file__).resolve().parents[1]
    policies_path = root / "examples" / "partner_policies.yaml"
    cases_path = root / "examples" / "synthetic_post_discharge_cases.yaml"

    registry = PolicyRegistry()
    for policy in load_policies_from_yaml(policies_path):
        registry.register(policy)

    audit_log = AuditLog()
    orchestrator = EscalationOrchestrator(audit_log)
    cases = load_post_discharge_cases(cases_path)

    passed = 0
    elevated_cases = 0
    clinician_resolved = 0

    print("AcuityBridge Post-Discharge Label-Check Benchmark (Synthetic Data Only)")
    print("=" * 78)
    print(f"{'ID':<12} {'Expected':<8} {'Actual':<8} {'Review':<7} {'Status':<6} Rules")
    print("-" * 78)

    for item in cases:
        policy = registry.get(item.context.org_id)
        result = evaluate_post_discharge(item.context, policy)
        actual_rules = [finding.rule_id for finding in result.findings]

        audit_log.append(
            AuditEntry(
                org_id=policy.org_id,
                actor_id="benchmark.runner",
                actor_role="SYSTEM",
                event_type=AuditEventType.LABEL_CHECK_EVALUATED,
                target_entity=item.context.participant_id,
                metadata={
                    "scenario_id": item.scenario_id,
                    "flag": result.flag.value,
                    "rule_ids": actual_rules,
                },
            )
        )

        ok = (
            result.flag == item.expected_flag
            and result.requires_human_review == item.expected_requires_human_review
            and set(actual_rules) == set(item.expected_rule_ids)
        )
        if ok:
            passed += 1

        if result.requires_human_review:
            elevated_cases += 1
            participant = Participant(
                participant_id=item.context.participant_id,
                org_id=policy.org_id,
                display_name=item.context.display_name,
            )
            esc_case = orchestrator.open_case(
                participant,
                result.flag,
                result.reasons,
                policy,
            )
            esc_case = orchestrator.send_alert(esc_case)
            esc_case = orchestrator.notify_clinician(esc_case, "clinician.benchmark")
            esc_case = orchestrator.acknowledge(esc_case, "clinician.benchmark")
            esc_case = orchestrator.resolve(
                esc_case,
                "clinician.benchmark",
                f"Reviewed synthetic post-discharge scenario {item.scenario_id}.",
            )
            report = generate_transparency_report(esc_case, result.reasons)
            assert report.case_id == esc_case.case_id
            clinician_resolved += 1

        status_label = "PASS" if ok else "FAIL"
        rules_text = ", ".join(actual_rules) if actual_rules else "(none)"
        print(
            f"{item.scenario_id:<12} {item.expected_flag.value:<8} {result.flag.value:<8} "
            f"{str(result.requires_human_review):<7} {status_label:<6} {rules_text}"
        )

    chain_valid, broken_at = audit_log.verify_chain()
    print("-" * 78)
    print(f"Scenarios matched:      {passed}/{len(cases)}")
    print(f"Elevated human gates:   {elevated_cases} opened, {clinician_resolved} resolved")
    print(f"Audit log entries:      {len(audit_log)} (chain valid={chain_valid}, broken_at={broken_at})")
    print("DISCLAIMER: Synthetic workflow benchmark only; not a medical device.")

    return 0 if (passed == len(cases) and chain_valid) else 1


if __name__ == "__main__":
    sys.exit(run_benchmark())
