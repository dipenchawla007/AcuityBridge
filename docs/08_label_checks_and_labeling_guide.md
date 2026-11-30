# Post-Discharge FDA-Label Checks & Clinician Labeling Guide

## Overview

The weeks following psychiatric hospitalization or crisis stabilization carry elevated risk for adverse medication events, missed laboratory surveillance, and suicidal behavior — particularly among veterans and adults navigating multi-provider care transitions.

`acuitybridge/label_checks.py` provides **deterministic, offline, policy-configurable workflow checks** anchored to published FDA prescribing labels (DailyMed `set_id` links), NLM RxNav/RxClass human medication catalogs (WHO ATC + RxCUI + human brand names), and LOINC laboratory codes.

> **Decision-Support & Non-Device CDS Scope:** Every check outputs a structured workflow flag (`GREEN`, `YELLOW`, `ORANGE`, `RED`), exact triggering evidence, and pinned DailyMed prescribing-label citations so a licensed Health Care Professional (HCP) can independently review the basis of every flag. No language model decides whether a flag fires, and the system never prescribes, discontinues, or alters treatment.

---

## 1. The Four Label-Based Workflow Check Families

All parameters below default to conservative values in `LabelCheckPolicy` (`acuitybridge/config.py`) and can be customized per partner organization.

### A. Opioid + Benzodiazepine Concurrent Use (`opioid_benzodiazepine`)
- **Rules:**
  - `OPIOID_BENZO_CONCURRENT` (`ORANGE` default): Fires when at least one `active` opioid and at least one `active` benzodiazepine appear together on the post-discharge list. Discontinued or held medications do not fire.
  - `OPIOID_BENZO_SEDATION_SIGNAL` (`RED`): Fires when concurrent active opioid + benzodiazepine use is compounded by check-in sedation/respiratory keywords or distress `>= orange_min_distress`.
- **FDA Label Basis:**
  - [Roxicodone (oxycodone) Boxed Warning](https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=5a8157d3-ba20-4abf-b0d4-6ad141b31d63) and [Ativan (lorazepam) Boxed Warning](https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=5fc0e987-61c9-40c4-b0d5-fcea07c8733e): Concomitant use can result in profound sedation, respiratory depression, coma, and death.
- **Buprenorphine OUD Clinical Nuance:**
  - When `buprenorphine` (e.g., Suboxone, Sublocade, Zubsolv, Subutex, `RxCUI 1819`) is involved, the finding automatically attaches the [Suboxone Section 5.3](https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=8a5edcf9-828c-4f97-b671-268ab13a8ecd) guidance: *treatment for opioid use disorder should not be categorically denied to patients taking benzodiazepines; coordinate care and safety planning instead.*
- **Drug Catalog:** WHO ATC `N02A`, `N07BC`, `R05DA` (excluding dextromethorphan, noscapine, lofexidine, heroin, and veterinary brands) plus levorphanol; benzodiazepines from `N05BA`, `N05CD`, `N03AE`.
- **Questions for Clinical Advisor Review:**
  1. Should methadone prescribed for OUD carry the same Section 5.3 coordination note as buprenorphine?
  2. Should non-benzodiazepine Z-drug sedatives (e.g., zolpidem, eszopiclone) or gabapentinoids be added in v1.0?
  3. Should documented short-term cross-tapers carry a distinct `YELLOW` reconciliation flag?

### B. Lithium Monitoring (`lithium_monitoring`)
- **Rules:**
  - `LITHIUM_LAB_OVERDUE` (`ORANGE`): Active lithium without a serum lithium result (`LOINC 14334-7` / `3719-2`) within `7` days post-discharge/dose-change (first 30 days) or `90` days in maintenance, or when the latest level predates a dose change older than 7 days.
  - `LITHIUM_LEVEL_ELEVATED` (`ORANGE`) / `LITHIUM_LEVEL_CRITICAL` (`RED`): Latest serum lithium `>= 1.2 mEq/L` (caution) or `>= 1.5 mEq/L` (critical).
  - `LITHIUM_RENAL_THYROID_OVERDUE` (`YELLOW`): Missing or stale (`> 180` days) creatinine/eGFR (`LOINC 2160-0`, `33914-3`, `48642-3`, `48643-1`, `62238-1`) or TSH (`LOINC 3016-3`, `11579-0`).
  - `LITHIUM_TOXICITY_SIGNAL` (`RED`): Active lithium with check-in toxicity warning indicators (e.g., coarse tremor, slurred speech, ataxia, confusion, vomiting).
- **FDA Label Basis:**
  - [Lithium carbonate Boxed Warning & Sections 2.2–2.3](https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=b839ff4b-f62d-41ab-a823-550a756d58ec) and [Lithobid Label](https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=f7f5b69a-c2a1-4586-a189-1475d41387c0).
- **Questions for Clinical Advisor Review:**
  1. Should post-change serum lithium checks default to 5 days or 7 days across outpatient clinics?
  2. Should maintenance serum lithium intervals in the first 90 days post-discharge be tightened from 90 days to 60 days?
  3. Should newly started interacting medications (thiazide diuretics, NSAIDs, ACE inhibitors / ARBs, metronidazole) be added as a dedicated v1.0 check?

### C. Clozapine ANC Monitoring (`clozapine_monitoring`)
- **Rules:**
  - `CLOZAPINE_ANC_OVERDUE` (`ORANGE`): Active clozapine without an ANC lab (`LOINC 751-8`, `753-4`, `26499-4`) within the documented cadence (`weekly`: 7d, `biweekly`: 14d, `monthly`: 30d; defaults conservatively to `weekly` when unspecified).
  - `CLOZAPINE_ANC_LOW` (`ORANGE`) / `CLOZAPINE_ANC_URGENT` (`RED`): General cohort `< 1500 /uL` (`ORANGE`) and `< 1000 /uL` (`RED`); documented Benign Ethnic Neutropenia (`ben_status=True`) `< 1000 /uL` (`ORANGE`) and `< 500 /uL` (`RED`).
  - `CLOZAPINE_INFECTION_SIGNAL` (`RED`): Active clozapine with check-in fever, sore throat, chills, or flu-like infection indicators.
- **FDA Label Basis:**
  - [Clozaril Boxed Warning & Section 2.3 Table 1](https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=90876802-0e3a-44c9-9ff7-1754dfbe736a).
- **Questions for Clinical Advisor Review:**
  1. Should partner policies allow a configurable 1–2 day outpatient lab-reporting grace period before flagging `CLOZAPINE_ANC_OVERDUE`?
  2. How should treatment interruptions (`held` > 48 hours) reset the post-restart monitoring cadence?
  3. Should eosinophilia or myocarditis symptom checks (chest pain, tachycardia, dyspnea in weeks 1–6) be added in v1.0?

### D. Antidepressants Under Age 25 (`antidepressant_under_25`)
- **Rules:**
  - `ANTIDEPRESSANT_UNDER_25_MONITORING` (`YELLOW`): Active antidepressant (WHO ATC `N06A`, excluding dietary supplements and brexanolone/zuranolone) in a participant with `age_years < 25` within `30` days of discharge, initiation, or dose change.
  - `ANTIDEPRESSANT_UNDER_25_ELEVATED_DISTRESS` (`ORANGE` at distress `>= 4.0`; `RED` at distress `>= 6.5`) and `ANTIDEPRESSANT_UNDER_25_SUICIDALITY_SIGNAL` (`RED` on suicidality/agitation/akathisia keywords).
- **FDA Label Basis:**
  - [Zoloft (sertraline) Boxed Warning & Section 5.1](https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=fda754f6-d0f3-4dce-a17a-927d64f912f7).
- **Questions for Clinical Advisor Review:**
  1. Should the post-start proactive monitoring window extend from 30 days to 90 days by default?
  2. Should atypical antipsychotics carrying the antidepressant suicidality boxed warning (e.g., quetiapine, aripiprazole, lurasidone) be included?
  3. Should low-dose trazodone or doxepin prescribed solely for sleep carry a configurable exclusion or lower-priority note?

---

## 2. Clinician Labeling Guide (Dual-Reviewer Validation Protocol)

The synthetic cases in `examples/synthetic_post_discharge_cases.yaml` initially reflect developer-authored expected flags to verify deterministic software behavior. Before production pilot claims, **independent clinical adjudication** is required:

1. **Synthetic Data Only:** Every benchmark case must remain 100% synthetic (no real patient or veteran PHI).
2. **Independent Clinical Judgment:** For each case, read the discharge timeline, medication list, lab history, age, and check-in notes. Decide **clinically** (do not merely trace code thresholds) what workflow flag (`GREEN`, `YELLOW`, `ORANGE`, `RED`) and check families should alert an outpatient clinician on `as_of`.
3. **Record Provenance:** Update each reviewed scenario with `label_status: "clinician-reviewed"`, reviewer credentials/initials, review date, and optional `reviewer_comment` whenever clinical judgment differs from current default parameters.
4. **Inter-Rater Reliability (Cohen's $\kappa$):** At least **20%** of cases (target cohort: **200+ synthetic veteran post-discharge cases**) should be labeled independently by a second licensed clinician (e.g., psychiatric pharmacist `BCPP` + psychiatrist/PMHNP) to report Cohen's $\kappa$ alongside per-rule precision, recall, and false-alert rate.
