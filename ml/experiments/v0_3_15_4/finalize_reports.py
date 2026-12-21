from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
CFG = ROOT / "ml/experiments/v0_3_15_4"
RUNTIME = ROOT / "runtime/v0_3_15_4"
REPORT = RUNTIME / "diagnostics"


def read_json(path: Path): return json.loads(path.read_text(encoding="utf-8"))
def sha(path: Path) -> str: return hashlib.sha256(path.read_bytes()).hexdigest()
def write(name: str, value: object) -> None: (REPORT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def main() -> int:
    protocol = yaml.safe_load((ROOT / "ml/protocols/v0_3_15_4_protocol.yaml").read_text(encoding="utf-8"))
    campaign = yaml.safe_load((CFG / "campaign.yaml").read_text(encoding="utf-8")); episodes = yaml.safe_load((CFG / "episode_schedule.yaml").read_text(encoding="utf-8"))["episodes"]
    split = yaml.safe_load((CFG / "split_manifest.yaml").read_text(encoding="utf-8"))["assignments"]
    capture = read_json(RUNTIME / "capture_report.json"); zeek = read_json(RUNTIME / "zeek_processing_report.json")
    feature = read_json(RUNTIME / "feature_provenance_report.json"); scenario = read_json(RUNTIME / "scenario_contract_report.json")
    policy = read_json(REPORT / "v0_3_15_4_policy_result.json"); audit = read_json(REPORT / "internal_audit_metrics.json")
    episode_audit = read_json(REPORT / "internal_audit_episode_metrics.json"); conformal_audit = read_json(REPORT / "calibration_conformal_audit.json")
    runtime = read_json(REPORT / "runtime_regression_report.json"); privacy = read_json(REPORT / "privacy_report.json")
    candidate_manifest = read_json(ROOT / "ml/artifacts/v0_3_15_4/candidate_manifest.json")
    # Команда проверяет только HTTP-профили. Остальные сценарии, CPU и сквозной путь не оценены.
    profiles = scenario["profiles"]
    policy.update({
        "v03154_redevelopment_passed": False, "candidate_ready_for_v0_3_15_5_prospective_evaluation": False,
        "scenario_contract_v2_passed": None, "scenario_label_validator_passed": None,
        "auth_failures_contract_passed": profiles["auth_failures"]["passed"],
        "web_probe_contract_passed": profiles["web_probe"]["passed"],
        "feature_provenance_coverage": feature["coverage"],
        "selected_candidate_id": candidate_manifest["candidate_id"],
        "selected_candidate_artifact_sha256": candidate_manifest["artifact_sha256"],
        "selected_candidate_manifest_sha256": sha(ROOT / "ml/artifacts/v0_3_15_4/candidate_manifest.json"),
        "internal_audit_gates": audit["gates"],
        "internal_audit_privacy_policy_passed": privacy["passed"], "auth_failures_internal_audit_recall": audit["metrics"]["per_class_recall"]["auth_failures"],
        "attack_macro_recall": audit["metrics"]["attack_macro_recall"], "attack_macro_f1": audit["metrics"]["attack_macro_f1"],
        "attack_episode_recall": episode_audit["attack_episode_recall"], "episode_alert_precision": episode_audit["episode_precision"],
        "benign_episode_far": episode_audit["benign_episode_false_alert_rate"], "fpr": audit["metrics"]["fpr"],
        "detection_by_second_window": episode_audit["detection_by_second"], "conformal_coverage": conformal_audit["overall_coverage"],
        "conformal_empty_set_rate": conformal_audit["empty_set_rate"], "runtime_regression_passed": runtime["all_gates_passed"],
        "source_sink_reconciliation_passed": None, "exact_latency_policy_passed": None,
        "resource_policy_passed": None,
    })
    write("v0_3_15_4_policy_result.json", policy)
    write("auth_failures_contract_report.json", profiles["auth_failures"])
    write("web_probe_contract_report.json", profiles["web_probe"])
    write("scenario_label_validation_report.json", scenario)
    contract = yaml.safe_load((CFG / "feature_contract_v2.yaml").read_text(encoding="utf-8"))
    write("feature_contract_report.json", {"schema_version": contract["schema_version"],
          "feature_count": len(contract["features"]), "contract_sha256": sha(CFG / "feature_contract_v2.yaml")})
    write("feature_provenance_report.json", feature)
    write("campaign_execution_report.json", {"campaign_id": campaign["campaign_id"], "revision": 2, **capture, "zeek_processed_count": zeek["processed_capture_count"], "session_count": campaign["session_count"], "warmup_count": campaign["warmup_count"], "scored_count": campaign["scored_count"]})
    write("split_manifest_report.json", {"counts": dict(Counter(row["split"] for row in split)),
                                         "assignments_sha256": sha(CFG / "split_manifest.yaml")})
    attack_lengths = {name: dict(Counter(row["length"] for row in episodes if row["class"] == name)) for name in protocol["scenario_taxonomy"]["stable_codes"]}
    variants = defaultdict(list)
    for row in episodes:
        if row["benign_variant"]: variants[row["benign_variant"]].append(row)
    write("episode_manifest_report.json", {"episode_count": len(episodes), "attack_episode_count": sum(x["kind"] == "attack" for x in episodes), "benign_episode_count": sum(x["kind"] == "benign" for x in episodes), "attack_class_counts": dict(Counter(x["class"] for x in episodes if x["kind"] == "attack")), "attack_length_counts": attack_lengths, "benign_length_counts": dict(Counter(x["length"] for x in episodes if x["kind"] == "benign")), "benign_variant_count": len(variants), "all_variants_exactly_twice_across_distinct_groups": all(len(x) == 2 and x[0]["session_group"] != x[1]["session_group"] for x in variants.values())})
    summary = f"""# Диагностика v0.3.15.4

Проверка двух HTTP-профилей — {scenario['validator_passed']}.
Для подтверждения сквозной задержки и допуска данных недостаточно.
"""
    (REPORT / "v0_3_15_4_summary.md").write_text(summary, encoding="utf-8", newline="\n")
    print(json.dumps({"reports_prepared": True, "stage_passed": policy["v03154_redevelopment_passed"]}, ensure_ascii=False))
    return 0 if policy["v03154_redevelopment_passed"] else 1


if __name__ == "__main__": raise SystemExit(main())
