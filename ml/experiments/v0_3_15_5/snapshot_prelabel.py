from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CFG = ROOT / "ml/experiments/v0_3_15_5"
REPORT = ROOT / "ml/reports/v0_3_15_5"
RUNTIME = ROOT / "runtime/v0_3_15_5"


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8")) if path.suffix == ".json" else yaml.safe_load(path.read_text(encoding="utf-8"))


def write(name: str, value: object) -> None:
    (REPORT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def main() -> int:
    if (REPORT / "pre_label_trial_lock.json").exists():
        raise RuntimeError("historical_trial_already_locked")
    campaign = load(CFG / "campaign.yaml")
    write("campaign_manifest.json", campaign)
    write("session_manifest.json", {"schema_version": "v03155_sessions_v1", "sessions": campaign["sessions"]})
    write("episode_schedule_manifest.json", load(CFG / "episode_schedule.yaml"))
    write("scenario_variant_manifest.json", load(CFG / "scenario_variant_manifest.yaml"))
    write("benign_variant_manifest.json", load(CFG / "benign_variant_manifest.yaml"))
    write("capture_integrity_report.json", load(RUNTIME / "capture_integrity_report.json"))
    write("feature_v2_provenance_report.json", load(RUNTIME / "feature_v2_provenance_report.json"))
    raise RuntimeError("independence_and_isolation_not_assessed")


if __name__ == "__main__":
    raise SystemExit(main())
