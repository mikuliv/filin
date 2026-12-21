"""Диагностическая проверка исторического допуска. Архив v0.3.15.5.1 неизменяем."""

from __future__ import annotations

import json
from pathlib import Path

from tools.audit.validate_v031551_bundle import validate as validate_bundle

ROOT = Path(__file__).resolve().parents[3]
REPORT = ROOT / "ml/reports/v0_3_15_5_1"
SCIENTIFIC_GATES = (
    "scientific_holdout_valid", "candidate_window_policy_passed", "candidate_per_class_policy_passed",
    "candidate_episode_policy_passed", "candidate_stateful_policy_passed", "candidate_calibration_policy_passed",
    "candidate_conformal_policy_passed",
)


def promotion_limitations(anchor, latency, resource, same_candidate, runtime_passed):
    """Проверка применима только к архиву v0.3.15.5.1, без допуска новых кандидатов."""
    issues = []
    if not same_candidate:
        issues.append("candidate_identity")
    if runtime_passed is not True:
        issues.append("integrated_runtime")
    issues.extend(name for name in SCIENTIFIC_GATES if anchor.get(name) is not True)
    # Генераторы e04e1e7, 9b65d13 и научная поправка 083cc18 не дают
    # подтвердить эти утверждения даже при наличии всех положительных флагов.
    if anchor.get("schema_version") == "v031551_scientific_evidence_anchor_v1":
        issues.append("synthetic_holdout")
    else:
        issues.append("unknown_scientific_anchor")
    if latency.get("schema_version") == "v031551_latency_v1":
        issues.append("interpolated_batch_timestamps")
    else:
        issues.append("unknown_latency_provenance")
    if resource.get("schema_version") == "v031551_resource_v1":
        issues.append("process_tree_not_monitored")
    else:
        issues.append("unknown_resource_provenance")
    return issues


def reports() -> dict:
    def read(name):
        return json.loads((REPORT / name).read_text(encoding="utf-8"))

    integrity = validate_bundle(REPORT / "v0_3_15_5_1_bundle_manifest.yaml",
                                REPORT / "v0_3_15_5_1_bundle_manifest.sha256", ROOT)
    anchor = read("scientific_evidence_anchor.json")
    lock = read("candidate_runtime_lock.json")
    identity_fields = ["candidate_id", "candidate_artifact_sha256", "candidate_manifest_sha256", "feature_contract_id", "feature_contract_sha256", "preprocessing_sha256", "calibration_sha256", "conformal_sha256", "class_mapping_sha256", "state_policy_sha256"]
    same_candidate = all(anchor.get(key) and anchor[key] == lock.get(key) for key in identity_fields)
    latency = read("exact_latency_report.json")
    resource = read("resource_report.json")
    runtime = read("integrated_runtime_report.json")
    limitations = promotion_limitations(anchor, latency, resource, same_candidate, runtime.get("integrated_runtime_passed"))
    return {"archive_integrity": integrity, "same_candidate": same_candidate,
            "historical_promotion": read("composite_promotion_decision.json")["candidate_v03154_promoted"],
            "composite_promotion_evidence_passed": not limitations, "limitations": limitations}


def main() -> int:
    result = reports()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["composite_promotion_evidence_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
