# Pre-Review Frozen Fingerprints — Independent Clinical Review Round 1

Recorded on **2026-12-02 (UTC)** prior to receiving any completed reviewer forms for Round 1 (`R01`–`R10`).

To preserve blinding while independent clinical review is underway, **no software outputs or case-level expected flags are published in this file**. Publishing these SHA-256 commitments on `main` establishes a public timestamp proving that the code, synthetic case inputs, parameter mappings, and pre-computed prototype outputs were fixed before reviewer responses arrived.

---

## 1. Frozen AcuityBridge Evaluator Version

- **Release / Base Commit:** `v0.2.0` (`bb6939d6141b6dde187de0557dff1df61e4d1af2`)
- **Partner Policy Comparator:** `clinic_alpha` (`examples/partner_policies.yaml`, default `LabelCheckPolicy`)
- **Pre-specified Clozapine Schedule Mapping:** `R06 -> weekly`, `R07 -> monthly`, `R08 -> unset` (engine default)

```text
8bfa8dbac600d196a05843af5306cc50e27fa92a8fac720d05acb3d0c36f35a3  acuitybridge/label_checks.py
6b6fdff040e33360439fe4bb612d6add87ea2bb398643bf8dea2bc1e1b766dbb  acuitybridge/config.py (at commit bb6939d)
99167c6bd023fbfa6fa5a1249327bd47d624ebb603edce8d99836e964f7db249  acuitybridge/config.py (working tree; LabelCheckPolicy unchanged)
99c2eab3f7640f72ef9ae9c127e07c190ac6d980bf9c569c3a9351300f1693d3  acuitybridge/data/drug_classes.json
12d2b8a48328689912f3e276f21395c6a1ba2c659b4fe87379f4b53b51b8b44e  acuitybridge/data/label_evidence.json
eb06f3182c26e3d480f0d53f5f90a6724ed57f59e4c4d714b6f4735acaf3e82d  examples/partner_policies.yaml
```

---

## 2. Frozen Round 1 Synthetic Case Inputs (`R01`–`R10`)

```text
dd3ceb0a1e49588ac5c944fc4c27b5ca9d5ef7556071bcf21810e1e5a8998bf8  cases.py
3bacad94bad4135471e9fe5ea30df0b1be6224c63f68dc9e0c92860b4412b66d  cases/R01.json
af2708c6da9ab7dd867442afd1be7191704543a1812c81492c2544aec6312e98  cases/R02.json
b662806a2c932b8c993721fd2971b97fb325a1fa638eac0055f99d8d4872faed  cases/R03.json
c9fe10b07a91f5f5a0894d12041ee28a17ad7e7612cb30854a9ca3af4a8e856d  cases/R04.json
eb40985a74313587f0f1d7230291c1647e0d440ae00c06de9c457c71f4a77017  cases/R05.json
0f0b27af257c50e6558c531ba2a47e64bee370fc709eb5ad87e557a20d058b22  cases/R06.json
64ad296d90fdd2f0823d6dc4cd9df3ba5c12e30822e9834cc90aa676e5da4cd0  cases/R07.json
63a8970ac0e52ab2064aef9e164ff9f5d2b372efbe1d0f0536e625d25ed7cbec  cases/R08.json
d5d79d48cff24847dc78e1237645a2f9162ca03e287f90682cabd2fca9b659e9  cases/R09.json
ce4fc85fd37a32e4601b14bb2a3a9b631aa2c9095e921cfe9d55e0efa4e7dcb5  cases/R10.json
```

---

## 3. Frozen Pre-Review Prototype Output Commitments

```text
5481234e1057d19af6c0416fda463f11643ea214807e513f1e8c050a530df154  internal/acuitybridge_outputs.json
e1152750982d5258968f0a03c23e35cf25b10de6308cebc8dd45c0223170cb79  internal/software_outputs.json
d0d6d230bd8202710e95a07c207579cc501219a090e33ec3278ba42afa9d530b  data/review_round1/verify_round1.py
```
