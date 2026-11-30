"""Build acuitybridge/data/drug_classes.json from NLM RxNav and RxClass.

Run manually when refreshing the offline human medication catalog::

    python3 scripts/build_drug_lists.py

Requires internet access when regenerating. Runtime label checks in
``acuitybridge.label_checks`` run 100% offline from the saved JSON file.

Classes come from WHO ATC classifications published in NLM RxClass:
  * opioid          N02A, N07BC, R05DA (plus levorphanol)
  * benzodiazepine  N05BA, N05CD, N03AE
  * antidepressant  N06A
  * lithium         N05AN
  * clozapine       clozapine only, from N05AH

Brand names come from RxNav related BN concepts with FDA-CVM veterinary-only
products explicitly excluded.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path


RXNAV = "https://rxnav.nlm.nih.gov/REST"
OUT = Path(__file__).resolve().parents[1] / "acuitybridge" / "data" / "drug_classes.json"

CLASSES = {
    "opioid": ["N02A", "N07BC", "R05DA"],
    "benzodiazepine": ["N05BA", "N05CD", "N03AE"],
    "antidepressant": ["N06A"],
    "lithium": ["N05AN"],
    "clozapine": ["N05AH"],
}

EXCLUDE = {
    "opioid": {
        "dextromethorphan": "cough suppressant without opioid-receptor agonist effect; not covered by the opioid boxed warning",
        "noscapine": "cough suppressant without opioid-receptor agonist effect",
        "lofexidine": "alpha-2 agonist used for opioid withdrawal, not an opioid",
        "heroin": "not a prescription medicine in the United States",
    },
    "antidepressant": {
        "St. John's wort extract": "dietary supplement, no FDA antidepressant labeling",
        "tryptophan": "dietary supplement, no FDA antidepressant labeling",
        "5-hydroxytryptophan": "dietary supplement, no FDA antidepressant labeling",
        "brexanolone": "boxed warning concerns sedation, not the antidepressant suicidality warning; review with clinical advisor",
        "zuranolone": "boxed warning concerns driving impairment, not the antidepressant suicidality warning; review with clinical advisor",
    },
}

KEEP_ONLY = {"clozapine": {"clozapine"}}
EXTRA = {"opioid": [("levorphanol", "6378")]}

SYNONYMS = {
    "buprenorphine": ["subutex"],
    "fentanyl": ["duragesic"],
    "hydrocodone": ["vicodin"],
    "chlordiazepoxide": ["librium"],
    "clorazepate dipotassium": ["clorazepate"],
    "fluvoxamine": ["luvox"],
    "imipramine": ["tofranil"],
    "lithium": ["lithium carbonate", "lithium citrate", "eskalith"],
    "clozapine": ["fazaclo"],
}

EXTRA_BRAND_RXCUIS = {"lithium": ["42351", "52105"]}

EXCLUDE_BRAND_NAMES = {
    "Simbadol": "veterinary-only feline buprenorphine product",
    "Zorbium": "veterinary-only feline buprenorphine product",
    "Butorphic": "veterinary-only butorphanol product",
    "Dolorex Solution": "veterinary-only equine butorphanol product",
    "Torbugesic": "veterinary-only butorphanol product",
    "Torphadine": "veterinary-only butorphanol product",
    "Vetorphic": "veterinary-only butorphanol product",
    "Calmera": "veterinary-only canine clomipramine product",
    "Caniquell": "veterinary-only canine clomipramine product",
    "Clomicalm": "veterinary-only canine clomipramine product",
    "RECONCILE": "veterinary-only canine fluoxetine product",
    "Mirataz": "veterinary-only feline mirtazapine product",
}


def get(path: str, params: dict | None = None) -> dict:
    url = f"{RXNAV}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, headers={"User-Agent": "AcuityBridge drug catalog builder"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    time.sleep(0.1)
    return data


def class_members(atc: str) -> list[tuple[str, str]]:
    data = get("rxclass/classMembers.json", {"classId": atc, "relaSource": "ATC"})
    members = data.get("drugMemberGroup", {}).get("drugMember", [])
    out = []
    for member in members:
        concept = member["minConcept"]
        if concept["tty"] in ("IN", "PIN"):
            out.append((concept["name"], concept["rxcui"]))
    return out


def brand_names(rxcui: str) -> list[str]:
    data = get(f"rxcui/{rxcui}/related.json", {"tty": "BN"})
    names = []
    for group in data.get("relatedGroup", {}).get("conceptGroup", []) or []:
        for concept in group.get("conceptProperties", []) or []:
            if concept["name"] not in EXCLUDE_BRAND_NAMES:
                names.append(concept["name"])
    return sorted(set(names))


def main() -> None:
    result: dict = {
        "retrieved": date.today().isoformat(),
        "source": "NLM RxNav and RxClass (WHO ATC classes); human brand names from RxNav related BN concepts",
        "classes": {},
        "excluded": {},
        "excluded_brand_names": EXCLUDE_BRAND_NAMES,
    }
    for cls, atc_codes in CLASSES.items():
        seen: dict[str, dict] = {}
        for atc in atc_codes:
            for name, rxcui in class_members(atc):
                if name in EXCLUDE.get(cls, {}):
                    continue
                if cls in KEEP_ONLY and name not in KEEP_ONLY[cls]:
                    continue
                seen.setdefault(rxcui, {"ingredient": name, "rxcui": rxcui, "atc": atc})
        for name, rxcui in EXTRA.get(cls, []):
            seen.setdefault(rxcui, {"ingredient": name, "rxcui": rxcui, "atc": "added"})
        entries = []
        for rxcui, entry in sorted(seen.items(), key=lambda kv: kv[1]["ingredient"]):
            entry["synonyms"] = SYNONYMS.get(entry["ingredient"], [])
            names = set(brand_names(rxcui))
            for extra in EXTRA_BRAND_RXCUIS.get(entry["ingredient"], []):
                names.update(brand_names(extra))
            entry["brand_names"] = sorted(names)
            entries.append(entry)
        result["classes"][cls] = entries
        result["excluded"][cls] = EXCLUDE.get(cls, {})
        print(f"{cls}: {len(entries)} ingredients")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
