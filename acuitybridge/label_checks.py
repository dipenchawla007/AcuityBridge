"""
FDA-Label-Based Post-Discharge Workflow Checks.

Deterministic, policy-configurable decision-support checks anchored to FDA
prescribing labels (openFDA / DailyMed ``set_id`` citations), NLM RxNav /
RxClass human drug classifications (WHO ATC + RxCUIs + brand names), and
LOINC laboratory codes for high-attention post-discharge care transitions:

1. **Opioid + Benzodiazepine concurrent use** (FDA Boxed Warning: profound
   sedation, respiratory depression, coma, and death; includes Suboxone
   Section 5.3 clinical coordination note when buprenorphine is involved).
2. **Lithium monitoring** (FDA Prescribing Label: narrow therapeutic index,
   post-discharge / post-dose-change serum lithium levels, renal/thyroid
   surveillance, and toxicity warning signals).
3. **Clozapine monitoring** (FDA Prescribing Label / Boxed Warning: severe
   neutropenia ANC cadence, general vs. documented BEN ANC thresholds, and
   infection warning signals).
4. **Antidepressants under age 25** (FDA Boxed Warning: increased risk of
   suicidal thoughts and behaviors in children, adolescents, and young adults
   under age 25, especially during initiation, dose changes, and early
   post-discharge windows).

**Human-in-the-loop invariant:** Every non-GREEN finding routes work to a
licensed clinician for independent review, acknowledgment, and documented
resolution. No language model decides whether a flag fires, and this module
does not prescribe, discontinue, or alter medications.

DISCLAIMER: This module is not a medical device and does not provide clinical
diagnoses, risk stratification, or treatment recommendations. Outputs are
policy-driven workflow flags for clinician review only.
"""

from __future__ import annotations

import copy
import enum
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field, model_validator

from acuitybridge.config import LabelCheckPolicy, PartnerPolicy
from acuitybridge.models import BiomarkerReading, CheckIn, RiskFlag
from acuitybridge.signal_evaluator import SignalEvaluationResult, _max_flag, evaluate_check_in


DATA_DIR = Path(__file__).resolve().parent / "data"
DRUG_CLASSES_PATH = DATA_DIR / "drug_classes.json"
LABEL_EVIDENCE_PATH = DATA_DIR / "label_evidence.json"

_WORD_TOKEN = re.compile(r"[a-z0-9]+")


# ---------------------------------------------------------------------------
# Enums & LOINC mappings
# ---------------------------------------------------------------------------

class MedicationClass(str, enum.Enum):
    """Normalized medication classes relevant to post-discharge label checks."""

    OPIOID = "opioid"
    BENZODIAZEPINE = "benzodiazepine"
    LITHIUM = "lithium"
    CLOZAPINE = "clozapine"
    ANTIDEPRESSANT = "antidepressant"
    OTHER = "other"


class MedicationStatus(str, enum.Enum):
    """Lifecycle status of a medication entry on a post-discharge list."""

    ACTIVE = "active"
    DISCONTINUED = "discontinued"
    HELD = "held"


class ClozapineSchedule(str, enum.Enum):
    """ANC monitoring cadence documented for active clozapine therapy."""

    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    MONTHLY = "monthly"


class LabType(str, enum.Enum):
    """Laboratory monitoring metrics referenced by post-discharge label checks."""

    SERUM_LITHIUM = "serum_lithium"
    ANC = "anc"
    CREATININE_EGFR = "creatinine_egfr"
    TSH = "tsh"


# Standard LOINC codes mapped onto canonical LabType values.
LOINC_TO_LAB_TYPE: dict[str, LabType] = {
    "14334-7": LabType.SERUM_LITHIUM,   # Lithium [Moles/volume] in Serum or Plasma
    "3719-2": LabType.SERUM_LITHIUM,    # Lithium [Mass/volume] in Serum or Plasma
    "751-8": LabType.ANC,               # Neutrophils [#/volume] in Blood by Automated count
    "753-4": LabType.ANC,               # Neutrophils [#/volume] in Blood by Manual count
    "26499-4": LabType.ANC,             # Neutrophils [#/volume] in Blood
    "2160-0": LabType.CREATININE_EGFR,  # Creatinine [Mass/volume] in Serum or Plasma
    "33914-3": LabType.CREATININE_EGFR, # eGFR (MDRD)
    "48642-3": LabType.CREATININE_EGFR, # eGFR non-Black
    "48643-1": LabType.CREATININE_EGFR, # eGFR CKD-EPI
    "62238-1": LabType.CREATININE_EGFR, # eGFR CKD-EPI 2009/2021
    "3016-3": LabType.TSH,              # Thyrotropin [Units/volume] in Serum or Plasma
    "11579-0": LabType.TSH,             # Thyrotropin [Units/volume] in Serum or Plasma (detection limit)
}


# ---------------------------------------------------------------------------
# Offline RxNav / RxClass drug index & DailyMed evidence loader
# ---------------------------------------------------------------------------

def _tokenize(text: str) -> list[str]:
    return _WORD_TOKEN.findall(text.lower())


def _contains_tokens(haystack: list[str], needle: tuple[str, ...]) -> bool:
    n = len(needle)
    if n == 0 or n > len(haystack):
        return False
    return any(tuple(haystack[i : i + n]) == needle for i in range(len(haystack) - n + 1))


class DrugCatalogIndex:
    """Offline whole-word and RxCUI medication index backed by NLM RxNav/RxClass data.

    Whole-word token matching guarantees that substrings such as ``"morphine"``
    never falsely match ``"hydromorphone"`` or ``"apomorphine"``.
    """

    def __init__(self, payload: dict[str, Any]) -> None:
        self.retrieved: str = str(payload.get("retrieved", ""))
        self._terms: list[tuple[tuple[str, ...], MedicationClass, str]] = []
        self._by_rxcui: dict[str, list[tuple[MedicationClass, str]]] = {}

        for raw_cls, entries in payload.get("classes", {}).items():
            med_class = MedicationClass(raw_cls)
            for entry in entries:
                ingredient = str(entry["ingredient"])
                rxcui = str(entry.get("rxcui", "")).strip()
                names = (
                    [ingredient]
                    + list(entry.get("synonyms", []))
                    + list(entry.get("brand_names", []))
                )
                for candidate in names:
                    toks = tuple(_tokenize(candidate))
                    if toks:
                        self._terms.append((toks, med_class, ingredient))
                if rxcui:
                    self._by_rxcui.setdefault(rxcui, []).append((med_class, ingredient))

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "DrugCatalogIndex":
        target = Path(path or DRUG_CLASSES_PATH)
        return cls(json.loads(target.read_text(encoding="utf-8")))

    def classify(
        self,
        name: str,
        rxcui: Optional[str] = None,
    ) -> set[tuple[MedicationClass, str]]:
        matches: set[tuple[MedicationClass, str]] = set()
        if rxcui:
            cleaned_rxcui = rxcui.strip()
            if cleaned_rxcui in self._by_rxcui:
                matches.update(self._by_rxcui[cleaned_rxcui])
        words = _tokenize(name)
        if words:
            for term_tokens, med_class, ingredient in self._terms:
                if _contains_tokens(words, term_tokens):
                    matches.add((med_class, ingredient))
        return matches

    def ingredients_for_class(
        self,
        name: str,
        med_class: MedicationClass,
        rxcui: Optional[str] = None,
    ) -> set[str]:
        return {ing for cls, ing in self.classify(name, rxcui) if cls == med_class}


_CATALOG_CACHE: Optional[DrugCatalogIndex] = None
_EVIDENCE_CACHE: Optional[dict[str, Any]] = None

# Deterministic priority order if a combination product matches multiple classes.
_CLASS_PRIORITY: tuple[MedicationClass, ...] = (
    MedicationClass.CLOZAPINE,
    MedicationClass.LITHIUM,
    MedicationClass.OPIOID,
    MedicationClass.BENZODIAZEPINE,
    MedicationClass.ANTIDEPRESSANT,
)


def default_drug_catalog() -> DrugCatalogIndex:
    global _CATALOG_CACHE
    if _CATALOG_CACHE is None:
        _CATALOG_CACHE = DrugCatalogIndex.load()
    return _CATALOG_CACHE


def _category_evidence(category: str) -> dict[str, Any]:
    global _EVIDENCE_CACHE
    if _EVIDENCE_CACHE is None:
        _EVIDENCE_CACHE = json.loads(LABEL_EVIDENCE_PATH.read_text(encoding="utf-8")).get(
            "categories", {}
        )
    return copy.deepcopy(_EVIDENCE_CACHE.get(category, {}))


def resolve_medication_classes(
    name: str,
    explicit_class: Optional[MedicationClass] = None,
    rxcui: Optional[str] = None,
) -> set[MedicationClass]:
    """Return all normalized ``MedicationClass`` values matched by a medication."""
    if explicit_class is not None:
        return {explicit_class}
    matched = {cls for cls, _ in default_drug_catalog().classify(name, rxcui)}
    return matched or {MedicationClass.OTHER}


def resolve_medication_class(
    name: str,
    explicit_class: Optional[MedicationClass] = None,
    rxcui: Optional[str] = None,
) -> MedicationClass:
    """Resolve a medication string or RxCUI to its primary ``MedicationClass``."""
    if explicit_class is not None:
        return explicit_class
    classes = resolve_medication_classes(name, rxcui=rxcui)
    for candidate in _CLASS_PRIORITY:
        if candidate in classes:
            return candidate
    return MedicationClass.OTHER


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class LabelSourceCitation(BaseModel):
    """Structured FDA DailyMed prescribing-label citation for clinician review."""

    label: str
    section: str
    statement: str
    label_date: str
    set_id: str
    url: str


class MedicationRecord(BaseModel):
    """One synthetic medication entry on a post-discharge medication list."""

    name: str = Field(..., min_length=1, max_length=120)
    rxcui: Optional[str] = Field(
        default=None,
        max_length=32,
        description="Optional NLM RxNorm ingredient RxCUI (e.g., '2626' for clozapine).",
    )
    drug_class: Optional[MedicationClass] = Field(
        default=None,
        description="Optional explicit class override; inferred offline from RxNav catalog when omitted.",
    )
    status: MedicationStatus = Field(default=MedicationStatus.ACTIVE)
    started_at: Optional[datetime] = Field(default=None)
    last_dose_change_at: Optional[datetime] = Field(default=None)
    prescribed_at_discharge: bool = Field(default=False)
    clozapine_schedule: Optional[ClozapineSchedule] = Field(
        default=None,
        description="ANC monitoring cadence for active clozapine (defaults to weekly).",
    )

    def resolved_class(self) -> MedicationClass:
        return resolve_medication_class(self.name, self.drug_class, self.rxcui)

    def resolved_classes(self) -> set[MedicationClass]:
        return resolve_medication_classes(self.name, self.drug_class, self.rxcui)

    def ingredients(self, med_class: MedicationClass) -> set[str]:
        return default_drug_catalog().ingredients_for_class(self.name, med_class, self.rxcui)


class LabRecord(BaseModel):
    """One synthetic laboratory monitoring result (by canonical type and/or LOINC code)."""

    lab_type: Optional[LabType] = Field(
        default=None,
        description="Canonical lab type; automatically resolved when a supported LOINC code is provided.",
    )
    loinc: Optional[str] = Field(
        default=None,
        max_length=24,
        description="Optional LOINC code (e.g., '14334-7' for serum lithium, '751-8' for ANC).",
    )
    value: float = Field(..., ge=0)
    unit: str = Field(default="", max_length=32)
    collected_at: datetime

    @model_validator(mode="after")
    def resolve_loinc_or_require_type(self) -> "LabRecord":
        if self.lab_type is None and self.loinc:
            mapped = LOINC_TO_LAB_TYPE.get(self.loinc.strip())
            if mapped is not None:
                self.lab_type = mapped
        if self.lab_type is None:
            raise ValueError(
                "LabRecord requires either 'lab_type' or a recognized 'loinc' code "
                f"({sorted(LOINC_TO_LAB_TYPE)})."
            )
        return self


class PostDischargeContext(BaseModel):
    """Synthetic post-discharge workflow snapshot for label-based review."""

    context_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    participant_id: str = Field(default_factory=lambda: str(uuid.uuid4()), max_length=80)
    org_id: str = Field(..., min_length=1, max_length=80)
    display_name: str = Field(default="Synthetic participant", max_length=120)
    age_years: int = Field(..., ge=0, le=120)
    discharged_at: datetime
    as_of: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    medications: list[MedicationRecord] = Field(default_factory=list, max_length=50)
    labs: list[LabRecord] = Field(default_factory=list, max_length=50)
    ben_status: bool = Field(
        default=False,
        description="Documented Benign Ethnic Neutropenia status for clozapine ANC thresholds.",
    )
    check_in: Optional[CheckIn] = Field(default=None)
    biomarker_readings: list[BiomarkerReading] = Field(default_factory=list, max_length=30)


class LabelCheckFinding(BaseModel):
    """One deterministic finding raised by a label-based workflow rule."""

    rule_id: str
    category: str
    flag: RiskFlag
    label_reference: str
    summary: str
    recommended_workflow_action: str
    clinical_note: Optional[str] = Field(
        default=None,
        description="Optional FDA label clinical nuance (e.g., Suboxone Section 5.3 OUD guidance).",
    )
    sources: list[LabelSourceCitation] = Field(
        default_factory=list,
        description="Pinned FDA DailyMed prescribing-label citations supporting independent HCP review.",
    )
    evidence: dict[str, Any] = Field(default_factory=dict)


class LabelEvaluationResult(BaseModel):
    """Combined result of label-based checks and optional check-in evaluation."""

    flag: RiskFlag
    reasons: list[str]
    findings: list[LabelCheckFinding]
    requires_human_review: bool
    evaluated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def to_signal_result(self) -> SignalEvaluationResult:
        """Convert to ``SignalEvaluationResult`` for orchestrator compatibility."""
        return SignalEvaluationResult(flag=self.flag, reasons=list(self.reasons))


# ---------------------------------------------------------------------------
# Rule evaluation engine
# ---------------------------------------------------------------------------

def evaluate_post_discharge(
    context: PostDischargeContext,
    policy: PartnerPolicy,
) -> LabelEvaluationResult:
    """Evaluate FDA-label-based post-discharge workflow checks against partner policy.

    Also folds in standard ``evaluate_check_in`` signals when ``context.check_in``
    or ``context.biomarker_readings`` are provided so baseline distress, keyword,
    and wearable escalations are never downgraded.
    """
    as_of = _to_utc(context.as_of)
    label_policy = policy.label_check_policy
    findings: list[LabelCheckFinding] = []
    flag = RiskFlag.GREEN
    reasons: list[str] = []

    if label_policy.enabled:
        active_meds = [m for m in context.medications if m.status == MedicationStatus.ACTIVE]

        if label_policy.check_opioid_benzodiazepine:
            findings.extend(_check_opioid_benzodiazepine(context, active_meds, policy, label_policy))

        if label_policy.check_lithium_monitoring:
            findings.extend(_check_lithium_monitoring(context, active_meds, as_of, label_policy))

        if label_policy.check_clozapine_monitoring:
            findings.extend(_check_clozapine_monitoring(context, active_meds, as_of, label_policy))

        if label_policy.check_antidepressant_under_25:
            findings.extend(_check_antidepressant_under_25(context, active_meds, as_of, label_policy))

    for finding in findings:
        flag = _max_flag(flag, finding.flag)
        note_suffix = f" Note: {finding.clinical_note}" if finding.clinical_note else ""
        reasons.append(
            f"[{finding.rule_id}] {finding.summary} ({finding.label_reference}){note_suffix}"
        )

    # Merge baseline check-in / biomarker signals when present.
    if context.check_in is not None or context.biomarker_readings:
        base_check_in = context.check_in or CheckIn(
            participant_id=context.participant_id,
            org_id=context.org_id,
        )
        base_result = evaluate_check_in(
            base_check_in,
            policy,
            context.biomarker_readings or None,
        )
        if base_result.flag != RiskFlag.GREEN:
            flag = _max_flag(flag, base_result.flag)
            reasons.extend(base_result.reasons)

    if not reasons:
        reasons.append(
            "All post-discharge label checks and signals are within GREEN workflow thresholds. "
            "Human review optional."
        )

    requires_review = flag in set(policy.human_review_required_flags)
    return LabelEvaluationResult(
        flag=flag,
        reasons=reasons,
        findings=findings,
        requires_human_review=requires_review,
        evaluated_at=as_of,
    )


# ---------------------------------------------------------------------------
# Individual label-based check rules
# ---------------------------------------------------------------------------

def _sources_for(category: str, extra: Optional[list[dict[str, str]]] = None) -> list[LabelSourceCitation]:
    ev = _category_evidence(category)
    raw_sources = list(ev.get("sources", [])) + list(extra or [])
    return [LabelSourceCitation.model_validate(item) for item in raw_sources]


def _check_opioid_benzodiazepine(
    context: PostDischargeContext,
    active_meds: list[MedicationRecord],
    policy: PartnerPolicy,
    cfg: LabelCheckPolicy,
) -> list[LabelCheckFinding]:
    opioids = [m for m in active_meds if MedicationClass.OPIOID in m.resolved_classes()]
    benzos = [m for m in active_meds if MedicationClass.BENZODIAZEPINE in m.resolved_classes()]
    if not opioids or not benzos:
        return []

    opioid_names = [m.name for m in opioids]
    benzo_names = [m.name for m in benzos]
    opioid_ingredients: set[str] = set()
    for med in opioids:
        opioid_ingredients.update(med.ingredients(MedicationClass.OPIOID))

    clinical_note: Optional[str] = None
    extra_sources: list[dict[str, str]] = []
    evidence_payload: dict[str, Any] = {
        "active_opioids": opioid_names,
        "active_benzodiazepines": benzo_names,
    }
    if "buprenorphine" in opioid_ingredients:
        bup_note = _category_evidence("opioid_benzodiazepine").get("notes", {}).get("buprenorphine")
        if bup_note:
            clinical_note = bup_note["statement"]
            extra_sources.append(bup_note)
            evidence_payload["buprenorphine_oud_note"] = clinical_note

    sources = _sources_for("opioid_benzodiazepine", extra_sources)
    findings: list[LabelCheckFinding] = [
        LabelCheckFinding(
            rule_id="OPIOID_BENZO_CONCURRENT",
            category="opioid_benzodiazepine",
            flag=cfg.opioid_benzo_flag,
            label_reference=(
                "FDA Boxed Warning: Concomitant use of opioids with benzodiazepines "
                "or other CNS depressants"
            ),
            summary=(
                f"Concurrent active opioid ({', '.join(opioid_names)}) and "
                f"benzodiazepine ({', '.join(benzo_names)}) on post-discharge list. "
                "Clinician reconciliation and safety review required."
            ),
            recommended_workflow_action=(
                "Route to assigned clinician for medication reconciliation, respiratory-risk "
                "counseling check, and documented resolution."
            ),
            clinical_note=clinical_note,
            sources=sources,
            evidence=evidence_payload,
        )
    ]

    matched_keywords = _match_check_in_keywords(
        context.check_in, cfg.opioid_benzo_sedation_keywords
    )
    high_distress = (
        context.check_in is not None
        and context.check_in.distress_level is not None
        and context.check_in.distress_level >= policy.escalation_thresholds.orange_min_distress
    )
    if matched_keywords or high_distress:
        details: list[str] = []
        if matched_keywords:
            details.append(f"sedation/respiratory indicators: {matched_keywords}")
        if high_distress and context.check_in is not None:
            details.append(f"elevated distress ({context.check_in.distress_level})")
        sedation_evidence: dict[str, Any] = {
            "active_opioids": opioid_names,
            "active_benzodiazepines": benzo_names,
            "matched_keywords": matched_keywords,
            "distress_level": None if context.check_in is None else context.check_in.distress_level,
        }
        if clinical_note:
            sedation_evidence["buprenorphine_oud_note"] = clinical_note
        findings.append(
            LabelCheckFinding(
                rule_id="OPIOID_BENZO_SEDATION_SIGNAL",
                category="opioid_benzodiazepine",
                flag=RiskFlag.RED,
                label_reference=(
                    "FDA Boxed Warning: Monitor closely for signs and symptoms of "
                    "respiratory depression and sedation"
                ),
                summary=(
                    f"Concurrent opioid + benzodiazepine compounded by {'; '.join(details)}. "
                    "Immediate clinician review required."
                ),
                recommended_workflow_action=(
                    "Open RED escalation case, suspend automated interaction, and route "
                    "for immediate clinician outreach per partner protocol."
                ),
                clinical_note=clinical_note,
                sources=sources,
                evidence=sedation_evidence,
            )
        )

    return findings


def _check_lithium_monitoring(
    context: PostDischargeContext,
    active_meds: list[MedicationRecord],
    as_of: datetime,
    cfg: LabelCheckPolicy,
) -> list[LabelCheckFinding]:
    lithium_meds = [m for m in active_meds if MedicationClass.LITHIUM in m.resolved_classes()]
    if not lithium_meds:
        return []

    findings: list[LabelCheckFinding] = []
    sources = _sources_for("lithium_monitoring")
    med_names = [m.name for m in lithium_meds]
    days_since_discharge = _days_between(context.discharged_at, as_of)

    recent_change_events: list[datetime] = []
    post_discharge_recent = False
    for med in lithium_meds:
        if med.prescribed_at_discharge and days_since_discharge <= 30.0:
            post_discharge_recent = True
        if med.started_at is not None and _days_between(med.started_at, as_of) <= 30.0:
            post_discharge_recent = True
            recent_change_events.append(_to_utc(med.started_at))
        if med.last_dose_change_at is not None and _days_between(med.last_dose_change_at, as_of) <= 30.0:
            post_discharge_recent = True
            recent_change_events.append(_to_utc(med.last_dose_change_at))

    if days_since_discharge <= 30.0:
        post_discharge_recent = True

    serum_window_days = (
        cfg.lithium_post_discharge_lab_window_days
        if post_discharge_recent
        else cfg.lithium_maintenance_lab_window_days
    )
    latest_change_at = max(recent_change_events) if recent_change_events else None

    latest_lithium_lab = _latest_lab(context.labs, LabType.SERUM_LITHIUM)
    if latest_lithium_lab is None:
        findings.append(
            LabelCheckFinding(
                rule_id="LITHIUM_LAB_OVERDUE",
                category="lithium_monitoring",
                flag=RiskFlag.ORANGE,
                label_reference=(
                    "FDA Prescribing Label (Lithium): Serum lithium monitoring "
                    "required due to narrow therapeutic index"
                ),
                summary=(
                    f"Active lithium ({', '.join(med_names)}) has no recorded serum lithium "
                    f"level within the {serum_window_days}-day monitoring window. "
                    "Clinician follow-up required."
                ),
                recommended_workflow_action=(
                    "Route to clinician to verify pending lab order or schedule serum lithium draw."
                ),
                sources=sources,
                evidence={
                    "medications": med_names,
                    "required_window_days": serum_window_days,
                    "latest_serum_lithium": None,
                },
            )
        )
    else:
        lab_age_days = _days_between(latest_lithium_lab.collected_at, as_of)
        predates_change = (
            latest_change_at is not None
            and _to_utc(latest_lithium_lab.collected_at) < latest_change_at
            and _days_between(latest_change_at, as_of) > cfg.lithium_post_discharge_lab_window_days
        )
        if lab_age_days > serum_window_days or predates_change:
            findings.append(
                LabelCheckFinding(
                    rule_id="LITHIUM_LAB_OVERDUE",
                    category="lithium_monitoring",
                    flag=RiskFlag.ORANGE,
                    label_reference=(
                        "FDA Prescribing Label (Lithium): Serum lithium monitoring "
                        "required after initiation, dose adjustment, and post-discharge"
                    ),
                    summary=(
                        f"Serum lithium level is overdue ({lab_age_days:.1f} days old vs. "
                        f"{serum_window_days}-day window) for active lithium "
                        f"({', '.join(med_names)}). Clinician review required."
                    ),
                    recommended_workflow_action=(
                        "Route to clinician to verify lab completion and arrange updated serum lithium check."
                    ),
                    sources=sources,
                    evidence={
                        "medications": med_names,
                        "lab_age_days": round(lab_age_days, 2),
                        "required_window_days": serum_window_days,
                        "predates_recent_change": predates_change,
                    },
                )
            )

        if latest_lithium_lab.value >= cfg.lithium_critical_min_meq_l:
            findings.append(
                LabelCheckFinding(
                    rule_id="LITHIUM_LEVEL_CRITICAL",
                    category="lithium_monitoring",
                    flag=RiskFlag.RED,
                    label_reference=(
                        "FDA Boxed Warning (Lithium): Toxicity is closely related to "
                        "serum lithium levels (>= 1.5 mEq/L)"
                    ),
                    summary=(
                        f"Recorded serum lithium level ({latest_lithium_lab.value} "
                        f"{latest_lithium_lab.unit or 'mEq/L'}) >= critical review threshold "
                        f"({cfg.lithium_critical_min_meq_l} mEq/L). Immediate clinician review required."
                    ),
                    recommended_workflow_action=(
                        "Open RED escalation case for urgent clinician review of lithium level."
                    ),
                    sources=sources,
                    evidence={
                        "serum_lithium": latest_lithium_lab.value,
                        "unit": latest_lithium_lab.unit or "mEq/L",
                        "threshold": cfg.lithium_critical_min_meq_l,
                        "collected_at": _to_utc(latest_lithium_lab.collected_at).isoformat(),
                    },
                )
            )
        elif latest_lithium_lab.value >= cfg.lithium_caution_min_meq_l:
            findings.append(
                LabelCheckFinding(
                    rule_id="LITHIUM_LEVEL_ELEVATED",
                    category="lithium_monitoring",
                    flag=RiskFlag.ORANGE,
                    label_reference=(
                        "FDA Prescribing Label (Lithium): Elevated serum lithium warrants "
                        "prompt clinician evaluation"
                    ),
                    summary=(
                        f"Recorded serum lithium level ({latest_lithium_lab.value} "
                        f"{latest_lithium_lab.unit or 'mEq/L'}) >= caution threshold "
                        f"({cfg.lithium_caution_min_meq_l} mEq/L). Clinician review required."
                    ),
                    recommended_workflow_action=(
                        "Route to clinician to review elevated serum lithium result and check-in status."
                    ),
                    sources=sources,
                    evidence={
                        "serum_lithium": latest_lithium_lab.value,
                        "unit": latest_lithium_lab.unit or "mEq/L",
                        "threshold": cfg.lithium_caution_min_meq_l,
                    },
                )
            )

    missing_or_stale_organs: list[str] = []
    for lab_type, label_name in (
        (LabType.CREATININE_EGFR, "renal (creatinine/eGFR)"),
        (LabType.TSH, "thyroid (TSH)"),
    ):
        latest = _latest_lab(context.labs, lab_type)
        if latest is None or _days_between(latest.collected_at, as_of) > cfg.lithium_renal_thyroid_window_days:
            missing_or_stale_organs.append(label_name)

    if missing_or_stale_organs:
        findings.append(
            LabelCheckFinding(
                rule_id="LITHIUM_RENAL_THYROID_OVERDUE",
                category="lithium_monitoring",
                flag=RiskFlag.YELLOW,
                label_reference=(
                    "FDA Prescribing Label (Lithium): Assess renal and thyroid function "
                    "before initiation and periodically during therapy"
                ),
                summary=(
                    f"Active lithium ({', '.join(med_names)}) is missing or overdue for "
                    f"{' and '.join(missing_or_stale_organs)} labs "
                    f"({cfg.lithium_renal_thyroid_window_days}-day window)."
                ),
                recommended_workflow_action=(
                    "Queue clinician review to confirm baseline or periodic renal/thyroid lab schedule."
                ),
                sources=sources,
                evidence={
                    "missing_or_stale_labs": missing_or_stale_organs,
                    "window_days": cfg.lithium_renal_thyroid_window_days,
                },
            )
        )

    matched_toxicity = _match_check_in_keywords(context.check_in, cfg.lithium_toxicity_keywords)
    if matched_toxicity:
        findings.append(
            LabelCheckFinding(
                rule_id="LITHIUM_TOXICITY_SIGNAL",
                category="lithium_monitoring",
                flag=RiskFlag.RED,
                label_reference=(
                    "FDA Boxed Warning (Lithium): Self-reported symptoms potentially "
                    "consistent with lithium toxicity require urgent clinical evaluation"
                ),
                summary=(
                    f"Active lithium participant reported toxicity-associated keywords: "
                    f"{matched_toxicity}. Immediate clinician review required."
                ),
                recommended_workflow_action=(
                    "Open RED escalation case and route immediately to on-call clinician."
                ),
                sources=sources,
                evidence={
                    "medications": med_names,
                    "matched_keywords": matched_toxicity,
                },
            )
        )

    return findings


def _check_clozapine_monitoring(
    context: PostDischargeContext,
    active_meds: list[MedicationRecord],
    as_of: datetime,
    cfg: LabelCheckPolicy,
) -> list[LabelCheckFinding]:
    clozapine_meds = [m for m in active_meds if MedicationClass.CLOZAPINE in m.resolved_classes()]
    if not clozapine_meds:
        return []

    findings: list[LabelCheckFinding] = []
    sources = _sources_for("clozapine_monitoring")
    med_names = [m.name for m in clozapine_meds]

    schedule_windows = {
        ClozapineSchedule.WEEKLY: cfg.clozapine_weekly_window_days,
        ClozapineSchedule.BIWEEKLY: cfg.clozapine_biweekly_window_days,
        ClozapineSchedule.MONTHLY: cfg.clozapine_monthly_window_days,
    }
    schedules = [m.clozapine_schedule or ClozapineSchedule.WEEKLY for m in clozapine_meds]
    strictest_schedule = min(schedules, key=lambda sched: schedule_windows[sched])
    required_window_days = schedule_windows[strictest_schedule]

    latest_anc = _latest_lab(context.labs, LabType.ANC)
    if latest_anc is None:
        findings.append(
            LabelCheckFinding(
                rule_id="CLOZAPINE_ANC_OVERDUE",
                category="clozapine_monitoring",
                flag=RiskFlag.ORANGE,
                label_reference=(
                    "FDA Prescribing Label / Boxed Warning (Clozapine): Regular ANC "
                    "monitoring required for severe neutropenia"
                ),
                summary=(
                    f"Active clozapine ({', '.join(med_names)}, {strictest_schedule.value} "
                    f"cadence) has no recorded ANC result within the "
                    f"{required_window_days}-day window. Clinician review required."
                ),
                recommended_workflow_action=(
                    "Route to clinician to verify ANC lab result before refill or next cycle."
                ),
                sources=sources,
                evidence={
                    "medications": med_names,
                    "schedule": strictest_schedule.value,
                    "required_window_days": required_window_days,
                    "latest_anc": None,
                },
            )
        )
    else:
        anc_age_days = _days_between(latest_anc.collected_at, as_of)
        if anc_age_days > required_window_days:
            findings.append(
                LabelCheckFinding(
                    rule_id="CLOZAPINE_ANC_OVERDUE",
                    category="clozapine_monitoring",
                    flag=RiskFlag.ORANGE,
                    label_reference=(
                        "FDA Prescribing Label / Boxed Warning (Clozapine): Regular ANC "
                        "monitoring required for severe neutropenia"
                    ),
                    summary=(
                        f"ANC lab is overdue ({anc_age_days:.1f} days old vs. "
                        f"{required_window_days}-day {strictest_schedule.value} cadence) "
                        f"for active clozapine ({', '.join(med_names)}). Clinician review required."
                    ),
                    recommended_workflow_action=(
                        "Route to clinician to follow up on overdue ANC draw."
                    ),
                    sources=sources,
                    evidence={
                        "medications": med_names,
                        "schedule": strictest_schedule.value,
                        "anc_age_days": round(anc_age_days, 2),
                        "required_window_days": required_window_days,
                    },
                )
            )

        urgent_cutoff = (
            cfg.clozapine_ben_anc_urgent_threshold
            if context.ben_status
            else cfg.clozapine_anc_urgent_threshold
        )
        review_cutoff = (
            cfg.clozapine_ben_anc_review_threshold
            if context.ben_status
            else cfg.clozapine_anc_review_threshold
        )
        cohort_label = "BEN" if context.ben_status else "general population"

        if latest_anc.value < urgent_cutoff:
            findings.append(
                LabelCheckFinding(
                    rule_id="CLOZAPINE_ANC_URGENT",
                    category="clozapine_monitoring",
                    flag=RiskFlag.RED,
                    label_reference=(
                        "FDA Prescribing Label / Boxed Warning (Clozapine): Severe/moderate "
                        "neutropenia ANC threshold requires immediate clinician review"
                    ),
                    summary=(
                        f"Recorded ANC ({latest_anc.value:.0f} {latest_anc.unit or '/uL'}) is "
                        f"below the urgent {cohort_label} threshold ({urgent_cutoff:.0f} /uL). "
                        "Immediate clinician review required."
                    ),
                    recommended_workflow_action=(
                        "Open RED escalation case for immediate hematologic/prescriber review."
                    ),
                    sources=sources,
                    evidence={
                        "anc_value": latest_anc.value,
                        "unit": latest_anc.unit or "/uL",
                        "ben_status": context.ben_status,
                        "urgent_threshold": urgent_cutoff,
                    },
                )
            )
        elif latest_anc.value < review_cutoff:
            findings.append(
                LabelCheckFinding(
                    rule_id="CLOZAPINE_ANC_LOW",
                    category="clozapine_monitoring",
                    flag=RiskFlag.ORANGE,
                    label_reference=(
                        "FDA Prescribing Label / Boxed Warning (Clozapine): Mild neutropenia "
                        "ANC threshold requires heightened clinician review"
                    ),
                    summary=(
                        f"Recorded ANC ({latest_anc.value:.0f} {latest_anc.unit or '/uL'}) is "
                        f"below the {cohort_label} review threshold ({review_cutoff:.0f} /uL). "
                        "Clinician review required."
                    ),
                    recommended_workflow_action=(
                        "Route to clinician to verify ANC trend and increased monitoring cadence."
                    ),
                    sources=sources,
                    evidence={
                        "anc_value": latest_anc.value,
                        "unit": latest_anc.unit or "/uL",
                        "ben_status": context.ben_status,
                        "review_threshold": review_cutoff,
                    },
                )
            )

    matched_infection = _match_check_in_keywords(context.check_in, cfg.clozapine_infection_keywords)
    if matched_infection:
        findings.append(
            LabelCheckFinding(
                rule_id="CLOZAPINE_INFECTION_SIGNAL",
                category="clozapine_monitoring",
                flag=RiskFlag.RED,
                label_reference=(
                    "FDA Prescribing Label / Boxed Warning (Clozapine): Promptly evaluate "
                    "fever, sore throat, or flu-like symptoms for neutropenia/infection"
                ),
                summary=(
                    f"Active clozapine participant reported infection warning indicators: "
                    f"{matched_infection}. Immediate clinician review required."
                ),
                recommended_workflow_action=(
                    "Open RED escalation case for immediate clinician evaluation and ANC check."
                ),
                sources=sources,
                evidence={
                    "medications": med_names,
                    "matched_keywords": matched_infection,
                },
            )
        )

    return findings


def _check_antidepressant_under_25(
    context: PostDischargeContext,
    active_meds: list[MedicationRecord],
    as_of: datetime,
    cfg: LabelCheckPolicy,
) -> list[LabelCheckFinding]:
    antidepressants = [
        m for m in active_meds if MedicationClass.ANTIDEPRESSANT in m.resolved_classes()
    ]
    if not antidepressants or context.age_years >= cfg.antidepressant_age_cutoff:
        return []

    findings: list[LabelCheckFinding] = []
    sources = _sources_for("antidepressant_under_25")
    med_names = [m.name for m in antidepressants]
    days_since_discharge = _days_between(context.discharged_at, as_of)
    window_days = cfg.antidepressant_high_attention_window_days

    in_high_attention_window = 0.0 <= days_since_discharge <= window_days
    if not in_high_attention_window:
        for med in antidepressants:
            if med.started_at is not None and 0.0 <= _days_between(med.started_at, as_of) <= window_days:
                in_high_attention_window = True
                break
            if (
                med.last_dose_change_at is not None
                and 0.0 <= _days_between(med.last_dose_change_at, as_of) <= window_days
            ):
                in_high_attention_window = True
                break

    if in_high_attention_window:
        findings.append(
            LabelCheckFinding(
                rule_id="ANTIDEPRESSANT_UNDER_25_MONITORING",
                category="antidepressant_under_25",
                flag=RiskFlag.YELLOW,
                label_reference=(
                    "FDA Boxed Warning (Antidepressants): Increased risk of suicidal "
                    "thoughts and behaviors in patients under age 25; close monitoring "
                    "during early treatment and dose changes"
                ),
                summary=(
                    f"Participant age {context.age_years} (< {cfg.antidepressant_age_cutoff}) "
                    f"on active antidepressant ({', '.join(med_names)}) within the "
                    f"{window_days}-day post-discharge/change monitoring window "
                    f"({days_since_discharge:.1f} days post-discharge). Proactive clinician check-in required."
                ),
                recommended_workflow_action=(
                    "Queue clinician follow-up review and verify early post-discharge contact plan."
                ),
                sources=sources,
                evidence={
                    "age_years": context.age_years,
                    "age_cutoff": cfg.antidepressant_age_cutoff,
                    "medications": med_names,
                    "days_since_discharge": round(days_since_discharge, 2),
                    "window_days": window_days,
                },
            )
        )

    matched_suicidality = _match_check_in_keywords(
        context.check_in, cfg.antidepressant_suicidality_keywords
    )
    if matched_suicidality:
        findings.append(
            LabelCheckFinding(
                rule_id="ANTIDEPRESSANT_UNDER_25_SUICIDALITY_SIGNAL",
                category="antidepressant_under_25",
                flag=RiskFlag.RED,
                label_reference=(
                    "FDA Boxed Warning (Antidepressants): Monitor closely for clinical "
                    "worsening, agitation, and emergence of suicidal thoughts in age < 25"
                ),
                summary=(
                    f"Participant age {context.age_years} on active antidepressant "
                    f"({', '.join(med_names)}) reported high-attention indicators: "
                    f"{matched_suicidality}. Immediate clinician review required."
                ),
                recommended_workflow_action=(
                    "Open RED escalation case, suspend automated interaction, and route "
                    "for immediate clinician outreach."
                ),
                sources=sources,
                evidence={
                    "age_years": context.age_years,
                    "medications": med_names,
                    "matched_keywords": matched_suicidality,
                },
            )
        )
    elif context.check_in is not None and context.check_in.distress_level is not None:
        distress = context.check_in.distress_level
        if distress >= cfg.antidepressant_under_25_distress_red:
            findings.append(
                LabelCheckFinding(
                    rule_id="ANTIDEPRESSANT_UNDER_25_ELEVATED_DISTRESS",
                    category="antidepressant_under_25",
                    flag=RiskFlag.RED,
                    label_reference=(
                        "FDA Boxed Warning (Antidepressants): Heightened escalation "
                        "sensitivity for participants under age 25"
                    ),
                    summary=(
                        f"Participant age {context.age_years} on active antidepressant "
                        f"reported distress ({distress}) >= under-{cfg.antidepressant_age_cutoff} "
                        f"RED threshold ({cfg.antidepressant_under_25_distress_red}). "
                        "Immediate clinician review required."
                    ),
                    recommended_workflow_action=(
                        "Open RED escalation case for immediate clinician review."
                    ),
                    sources=sources,
                    evidence={
                        "age_years": context.age_years,
                        "medications": med_names,
                        "distress_level": distress,
                        "threshold": cfg.antidepressant_under_25_distress_red,
                    },
                )
            )
        elif distress >= cfg.antidepressant_under_25_distress_orange:
            findings.append(
                LabelCheckFinding(
                    rule_id="ANTIDEPRESSANT_UNDER_25_ELEVATED_DISTRESS",
                    category="antidepressant_under_25",
                    flag=RiskFlag.ORANGE,
                    label_reference=(
                        "FDA Boxed Warning (Antidepressants): Heightened escalation "
                        "sensitivity for participants under age 25"
                    ),
                    summary=(
                        f"Participant age {context.age_years} on active antidepressant "
                        f"reported distress ({distress}) >= under-{cfg.antidepressant_age_cutoff} "
                        f"ORANGE threshold ({cfg.antidepressant_under_25_distress_orange}). "
                        "Clinician review required."
                    ),
                    recommended_workflow_action=(
                        "Open ORANGE escalation case and suspend automated interaction pending clinician review."
                    ),
                    sources=sources,
                    evidence={
                        "age_years": context.age_years,
                        "medications": med_names,
                        "distress_level": distress,
                        "threshold": cfg.antidepressant_under_25_distress_orange,
                    },
                )
            )

    return findings


# ---------------------------------------------------------------------------
# Synthetic test-set loader
# ---------------------------------------------------------------------------

class SyntheticPostDischargeCase(BaseModel):
    """One labeled scenario in a synthetic post-discharge test set."""

    scenario_id: str
    title: str
    description: str = ""
    category: str
    context: PostDischargeContext
    expected_flag: RiskFlag
    expected_rule_ids: list[str] = Field(default_factory=list)
    expected_requires_human_review: bool


def load_post_discharge_cases(path: str | Path) -> list[SyntheticPostDischargeCase]:
    """Load synthetic post-discharge scenarios from a YAML file."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Post-discharge test set not found: {path}")
    with open(path, "r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise ValueError("YAML file must contain a top-level 'cases' list.")
    return [SyntheticPostDischargeCase.model_validate(item) for item in raw["cases"]]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _days_between(earlier: datetime, later: datetime) -> float:
    return (_to_utc(later) - _to_utc(earlier)).total_seconds() / 86400.0


def _latest_lab(labs: list[LabRecord], lab_type: LabType) -> Optional[LabRecord]:
    matching = [lab for lab in labs if lab.lab_type == lab_type]
    if not matching:
        return None
    return max(matching, key=lambda lab: _to_utc(lab.collected_at))


def _match_check_in_keywords(
    check_in: Optional[CheckIn],
    keywords: list[str],
) -> list[str]:
    if check_in is None or not keywords:
        return []
    haystack_flags = {kw.strip().lower() for kw in check_in.keyword_flags if kw.strip()}
    notes_lower = check_in.notes.lower()
    matched: list[str] = []
    for kw in keywords:
        needle = kw.strip().lower()
        if not needle:
            continue
        if needle in haystack_flags or re.search(
            rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])",
            notes_lower,
        ):
            matched.append(kw)
    return matched
