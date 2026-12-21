from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RUNTIME = ROOT / "runtime/v0_3_15_5"
REPORT = RUNTIME / "diagnostics"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(name: str):
    return json.loads((REPORT / name).read_text(encoding="utf-8"))


def write(name: str, value: object) -> None:
    (REPORT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def main() -> int:
    REPORT.mkdir(parents=True, exist_ok=True)
    before = json.loads((RUNTIME / "historical_hashes_before.json").read_text(encoding="utf-8"))
    changed = [path for path, expected in before.items() if not (ROOT / path).is_file() or sha(ROOT / path) != expected]
    backend = subprocess.check_output(["git", "rev-parse", "HEAD:backend"], cwd=ROOT, text=True).strip()
    historical = {"historical_file_count": len(before), "changed_files": changed,
                  "historical_stages_unchanged": bool(before) and not changed,
                  "backend_tree_after": backend,
                  "backend_tree_unchanged": backend == "04218a4eb01534950efd5f7d6390f1a575cacbc8"}
    write("historical_integrity_report.json", historical)
    window = load("candidate_window_metrics.json"); episode = load("candidate_episode_metrics.json")
    conformal = load("conformal_metrics.json")
    scientific = load("scientific_gate_report.json")
    promotion = load("promotion_decision.json")
    policy = {
        "stage": "v0.3.15.5", "stage_status": "diagnostic_only",
        "historical_stages_unchanged": historical["historical_stages_unchanged"],
        "candidate_window_policy_passed": scientific["candidate_window_policy_passed"],
        "candidate_per_class_policy_passed": scientific["candidate_per_class_policy_passed"],
        "candidate_episode_policy_passed": scientific["candidate_episode_policy_passed"],
        "candidate_stateful_policy_passed": scientific["candidate_stateful_policy_passed"],
        "candidate_calibration_policy_passed": load("calibration_metrics.json")["candidate_calibration_policy_passed"],
        "candidate_conformal_policy_passed": conformal["candidate_conformal_policy_passed"],
        "candidate_benign_recall": window["benign_recall"], "candidate_fpr": window["fpr"],
        "candidate_attack_macro_recall": window["attack_macro_recall"], "candidate_attack_macro_f1": window["attack_macro_f1"],
        "candidate_auth_failures_recall": window["per_class"]["auth_failures"]["recall"],
        "candidate_beacon_recall": window["per_class"]["beacon"]["recall"],
        "candidate_low_rate_dos_recall": window["per_class"]["low_rate_dos"]["recall"],
        "candidate_port_scan_recall": window["per_class"]["port_scan"]["recall"],
        "candidate_web_probe_recall": window["per_class"]["web_probe"]["recall"],
        "candidate_attack_episode_recall": episode["attack_episode_recall"], "candidate_episode_alert_precision": episode["episode_alert_precision"],
        "candidate_benign_episode_far": episode["benign_episode_far"], "candidate_detection_by_second_window": episode["detection_by_second_window"],
        "candidate_conformal_coverage": conformal["overall_coverage"], "candidate_conformal_empty_set_rate": conformal["empty_set_rate"],
        "candidate_conformal_wrong_only_rate": conformal["wrong_only_rate"],
        "integrated_runtime_passed": promotion["integrated_runtime_passed"],
        "promotion_decision": promotion["promotion_decision"],
    }
    write("v0_3_15_5_policy_result.json", policy)
    summary = f"""# Диагностика v0.3.15.5

Пригодность кандидата для следующего этапа не установлена.
Научные критерии выполнены полностью — {scientific['all_absolute_scientific_gates_passed']}.
Доля правильных ответов по окнам — {window['accuracy']}.
"""
    (REPORT / "v0_3_15_5_summary.md").write_text(summary, encoding="utf-8", newline="\n")
    print(json.dumps({"stage_status": policy["stage_status"], "promoted": promotion["candidate_v03154_promoted"]}))
    return 0 if promotion["candidate_v03154_promoted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
