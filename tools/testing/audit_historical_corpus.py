"""Report whether the optional historical research corpus is available.

Absence is reported as NOT_REPRODUCIBLE and is not converted into a skipped or
successful scientific test.  ``--require-full-corpus`` is the fail-closed gate
for an environment that claims to run the complete historical suite.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

REQUIRED_SENTINELS = {
    "v0.3.3 model": "ml/artifacts/v0_3_3/frozen_network_sensor_v0_3_v031.joblib",
    "v0.3.4 candidate manifest": "ml/experiments/v0_3_4/frozen_candidate_manifest.yaml",
    "v0.3.10 reports": "ml/reports/v0_3_10/candidate_selection.json",
    "v0.3.11 reports": "ml/reports/v0_3_11/v0_3_11_policy_result.json",
    "v0.3.12 reports": "ml/reports/v0_3_12/v0_3_12_policy_result.json",
    "v0.3.12.1 reports": "ml/reports/v0_3_12_1/v0_3_12_1_audit_result.json",
    "v0.3.12.2 reports": "ml/reports/v0_3_12_2/v0_3_12_2_policy_result.json",
    "v0.3.13 reports": "ml/reports/v0_3_13/v0_3_13_policy_result.json",
    "v0.3.14 reports": "ml/reports/v0_3_14/v0_3_14_summary.md",
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def audit(root: Path = ROOT) -> dict:
    materials=[]
    for role, relative in REQUIRED_SENTINELS.items():
        target=root/relative; present=target.is_file()
        materials.append({"role":role,"path":relative,"present":present,"sha256":sha256(target) if present else None,"tracked":False,"distribution_status":"not_approved_for_automatic_git_inclusion"})
    missing=[row["path"] for row in materials if not row["present"]]
    return {"schema_version":"filin_historical_corpus_audit_v1","status":"REPRODUCIBLE" if not missing else "NOT_REPRODUCIBLE","clean_clone_required":False,"external_corpus_required":True,"missing_count":len(missing),"missing":missing,"materials":materials}


def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,default=ROOT)
    parser.add_argument("--require-full-corpus",action="store_true")
    args=parser.parse_args(); payload=audit(args.root)
    print(json.dumps(payload,ensure_ascii=False,indent=2))
    return 1 if args.require_full_corpus and payload["missing_count"] else 0


if __name__=="__main__":
    raise SystemExit(main())
