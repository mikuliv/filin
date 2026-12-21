"""Диагностика архива 7d01bad. Автоматический допуск и перезапись отчётов исключены."""

from __future__ import annotations

import hashlib
import json
import platform
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from ml.experiments.v0_3_15_4.model_integrity import load_verified
import numpy as np
import pandas as pd
import yaml
from sklearn.metrics import confusion_matrix, precision_recall_fscore_support

from ml.experiments.v0_3_15_4.candidate import CLASSES, joint_probabilities
from ml.experiments.v0_3_15_4.train_candidate import metrics
from tools.lab_console.v0472_stage import class_center, feature_order

from tools.lab_console.historical_campaigns import archive_status

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "ml" / "reports" / "v0_4_7_3"
RUNTIME = ROOT / "runtime" / "lab_console" / "v0_4_7_3"
PROTOCOL = ROOT / "incident_reconstruction" / "protocols" / "v0_4_7_3_protocol_r1.yaml"
START = "6771d362c6e61a65b84c52767dd1a07204a4b507"
V0471 = "fe5252f4293b61f5c32de4deb7a4e43c3f50462a"
ACTIVE_ID = "v03154:65a3dd912d845bc1"
PROPOSAL_ID = "proposal:v0472:f02d06231e65df6f"
OLD_ID = "proposal:v046:9d93cdc53689b0f5"
ACTIVE_ARTIFACT = "65a3dd912d845bc1d6e44247bb8b98fe228a7a4e0496d56a73857febbaa4df87"
PROPOSAL_ARTIFACT = "6b5297001c5e053878ddfc4cacb3619dc8e158cb4f1862e711f303ecb0420e56"
PROPOSAL_SEMANTIC = "f02d06231e65df6f1fe1b0af9acae24befa53dc3863cc50f284ea59f1c1d08b6"
CLASS_LIST = list(CLASSES)
RATE_FEATURES = {
    "connection_completion_rate", "failed_connection_rate", "failed_then_successful_connection_rate", "long_lived_flow_share",
    "long_lived_flow_persistence", "orig_packet_share", "periodicity_stability", "response_bytes_share", "response_direction_balance",
    "retry_recovery_rate", "service_availability_recovery_evidence", "success_response_share", "target_responsiveness_ratio",
    "tcp_flow_share", "udp_flow_share",
}


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runtime_write(relative: str, value: Any) -> Path:
    path = RUNTIME / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return path


def protocol_value() -> tuple[dict, str]:
    value = yaml.safe_load(PROTOCOL.read_text(encoding="utf-8"))
    if value["status"] != "frozen_before_control_data_generation_and_official_inference":
        raise RuntimeError("protocol_not_frozen")
    if value["starting_head"] != START:
        raise RuntimeError("protocol_starting_head_mismatch")
    return value, file_sha(PROTOCOL)


def generate_control_data() -> tuple[list[dict], list[dict], dict, dict]:
    order = feature_order()
    public_rows: list[dict] = []
    labels: list[dict] = []
    sessions: list[dict] = []
    for class_index, class_name in enumerate(CLASS_LIST):
        center = class_center(class_name)
        for variant in range(6):
            seed = 473000 + class_index * 100 + variant
            rng = np.random.default_rng(seed)
            session_token = f"ses-v0473-{class_index:02x}{variant:02x}-{digest([seed, class_index, variant])[:12]}"
            scenario_token = f"scn-v0473-{digest({'seed': seed, 'variant': variant})[:18]}"
            temporal = f"burst-ramp-{(variant * 5 + class_index * 3) % 17:02d}"
            topology = f"mesh-{(class_index * 11 + variant * 7) % 29:02d}-{(variant + 3) % 9:02d}"
            parameters = {"intensity_band": 31 + variant * 7 + class_index, "phase_shift": (variant * 13 + class_index * 5) % 61,
                          "background_profile": f"distractor-{(variant + class_index * 2) % 11:02d}"}
            sessions.append({"session_token": session_token, "scenario_token": scenario_token, "seed_commitment": digest({"namespace": "v0473-blind-control-r1", "seed": seed}),
                             "class_support": 180, "temporal_structure": temporal, "network_structure": topology,
                             "scenario_parameter_commitment": digest(parameters), "variant": variant + 1})
            for index in range(180):
                phase = np.sin((index + 1) * (variant + 2) / 37.0) * 0.012
                features: dict[str, float] = {}
                for position, name in enumerate(order):
                    base = float(center[name])
                    scale = max(abs(base) * 0.032, 0.0025)
                    structural = ((position + 3) * (variant + 5) % 19 - 9) * scale * 0.004
                    candidate = base + float(rng.normal(0, scale)) + base * phase + structural + (index + 1) * 1e-8
                    if name in RATE_FEATURES:
                        candidate = min(1.0, max(0.0, candidate))
                    features[name] = candidate
                object_token = f"obj-v0473-{digest([session_token, index, 'object'])[:24]}"
                capture_token = f"cap-v0473-{digest([session_token, index, 'capture'])[:24]}"
                warmup = index < 8
                public_rows.append({"object_token": object_token, "capture_token": capture_token, "session_token": session_token,
                                    "time_offset_seconds": index * 3, "warmup": warmup, "features": features})
                labels.append({"object_token": object_token, "session_token": session_token, "true_class": class_name,
                               "episode_token": f"episode-{session_token}", "warmup": warmup})
    data_semantic = digest([{"session": x["session_token"], "scenario": x["scenario_token"], "seed": x["seed_commitment"],
                             "temporal": x["temporal_structure"], "network": x["network_structure"]} for x in sessions] +
                           [{"object": x["object_token"], "features": x["features"]} for x in public_rows])
    control_pack_id = "blind-pack:v0473:" + data_semantic[:16]
    lineage_id = "blind-lineage:v0473:" + digest({"pack": control_pack_id, "protocol": file_sha(PROTOCOL)})[:16]
    catalog = {"schema_version": "blind_control_data_catalog_v0473_v1", "control_pack_id": control_pack_id,
               "validation_lineage_id": lineage_id, "source_kind": "locally_generated_synthetic_network_features",
               "generator_namespace": "v0473-blind-control-r1", "session_count": len(sessions), "source_object_count": len(public_rows),
               "scored_window_count": sum(not x["warmup"] for x in public_rows), "warmup_window_count": sum(x["warmup"] for x in public_rows),
               "class_support": dict(Counter(x["true_class"] for x in labels if not x["warmup"])), "sessions": sessions,
               "feature_contract": "network_features_v2", "class_contract": "network_classes_v2", "content_semantic_sha256": data_semantic,
               "real_data_input_count": 0, "personal_data_input_count": 0, "external_organization_data_count": 0,
               "runtime_only": True, "distribution_allowed": False, "license_status": "separate_license_required", "provenance_status": "verified"}
    metadata = {"schema_version": "blind_control_pack_v0473_v1", "control_pack_id": control_pack_id,
                "validation_lineage_id": lineage_id, "catalog_semantic_sha256": data_semantic, "session_count": len(sessions),
                "source_object_count": len(public_rows), "scored_window_count": catalog["scored_window_count"],
                "scenario_count": len(sessions), "class_count": len(CLASS_LIST), "variants_per_class": 6,
                "warmup_windows_per_session": 8, "runtime_only": True, "committed": False, "frozen": True}
    return public_rows, labels, catalog, metadata


def novelty_and_isolation(rows: list[dict], catalog: dict) -> tuple[dict, dict]:
    """Совпадение достаточно для отказа даже при частичной базе сравнения.

    Доступные файлы не покрывают v0.4.6 и все ранние лабораторные наборы.
    Разные пространства имён seed и разные описания структуры несопоставимы.
    """
    sources = {}
    base = ROOT / "runtime/lab_console"
    for path in sorted((base / "v0_4_7/validations").glob("blind-*/inference/input-package.json")):
        sources[path.relative_to(base).as_posix()] = json.loads(path.read_text(encoding="utf-8"))["rows"]
    for name in ("development.json", "sealed-internal-screening-features.json"):
        path = base / "v0_4_7_2/data" / name
        if path.is_file():
            sources[path.relative_to(base).as_posix()] = json.loads(path.read_text(encoding="utf-8"))

    def identifiers(records):
        result = defaultdict(set)
        for row in records:
            for field in ("session", "object", "capture", "scenario"):
                value = row.get(field + "_token") or row.get(field + "_id")
                if value:
                    result[field + "_id"].add(value)
            if row.get("features"):
                result["normalized_feature_row"].add(digest(row["features"]))
        return result

    current = identifiers([*rows, *catalog["sessions"]])
    references = {name: identifiers(records) for name, records in sources.items()}
    checks = []
    for field in ("session_id", "object_id", "capture_id", "scenario_id", "normalized_feature_row",
                  "generator_seed", "file_sha256", "semantic_sha256", "temporal_sequence",
                  "network_structure", "scenario_parameters", "derived_copy"):
        compared = [name for name, data in references.items() if data[field] and current[field]]
        overlap = set().union(*(references[name][field] & current[field] for name in compared))
        checks.append({"domain": field, "compared_sources": compared,
                       "overlap_count": len(overlap) if compared else None,
                       "status": "failed" if overlap else "NOT_ASSESSABLE"})
    status = "failed" if any(item["status"] == "failed" for item in checks) else "NOT_ASSESSABLE"
    novelty = {"scenario_count": len(catalog["sessions"]), "status": status}
    return novelty, {"checks": checks, "status": status}


def role_model() -> dict:
    names = {
        "control_data_custodian": "хранитель контрольных данных", "inference_operator": "исполнитель применения моделей",
        "evaluation_operator": "исполнитель оценки", "validation_reviewer": "специалист по внутреннему рассмотрению", "observer": "наблюдатель",
    }
    roles = []
    for index, (role, display) in enumerate(names.items(), 1):
        roles.append({"role": role, "display_name": display, "capability_token": "cap-v0473-" + digest([role, index])[:24],
                      "workspace": f"workspaces/{role}", "separate_access_log": True,
                      "label_access": role in {"control_data_custodian", "evaluation_operator"},
                      "prediction_mutation": role == "inference_operator"})
    return {"schema_version": "blind_validation_role_assignment_v0473_v1", "independence_status": "internal_role_separated_blind",
            "display_name": "Внутренняя слепая проверка с техническим разделением ролей", "external_reviewer_count": 0,
            "roles": roles, "one_person_multiple_roles_allowed": True, "technical_separation_enforced": True}


def lineage_map() -> dict:
    v47 = json.loads((ROOT / "ml/reports/v0_4_7/blind_acceptance_gate.json").read_text(encoding="utf-8"))["results"]
    v472 = json.loads((ROOT / "ml/reports/v0_4_7_2/corrective_gate_result.json").read_text(encoding="utf-8"))["results"]
    entries = []
    for index, row in enumerate(v47, 1):
        entries.append({"source_stage": "v0.4.7", "source_criterion_id": row["criterion_id"], "source_result": row["status"],
                        "mapped_v0_4_7_3_criterion_ids": [f"blind-v0473-source-v047-{index:02d}"], "mapping_kind": "preserved",
                        "rationale": "Обязательное требование исходной слепой проверки сохранено без ослабления.", "mandatory": True,
                        "preserved_semantics": True, "limitations": []})
    for index, row in enumerate(v472, 1):
        entries.append({"source_stage": "v0.4.7.2", "source_criterion_id": row["criterion_id"], "source_result": row["status"],
                        "mapped_v0_4_7_3_criterion_ids": [f"blind-v0473-source-v0472-{index:02d}"], "mapping_kind": "strengthened",
                        "rationale": "Корректирующее требование повторно проверяется на новом слепом наборе.", "mandatory": True,
                        "preserved_semantics": True, "limitations": []})
    return {"schema_version": "blind_criterion_lineage_map_v1", "map_id": "criterion-lineage-v0473-r1", "source_count": len(entries),
            "entries": entries, "unmapped_count": 0, "previous_failure_count": 6, "corrective_action_count": 7, "frozen_before_inference": True}


def prepare_runtime(public_rows: list[dict], labels: list[dict], catalog: dict, metadata_pack: dict, protocol_sha: str) -> tuple[dict, dict, dict]:
    if RUNTIME.exists():
        raise FileExistsError(RUNTIME)

    for relative in ("custodian", "inference", "evaluation", "review", "screenshots", "audit"):
        (RUNTIME / relative).mkdir(parents=True, exist_ok=True)
    input_core = {"schema_version": "blind_input_package_v0473_v1", "control_pack_id": catalog["control_pack_id"],
                  "rows": public_rows, "feature_contract": "network_features_v2", "feature_order": feature_order(),
                  "warmup_policy": "first_8_windows_per_session", "scoring_policy": "exclude_predeclared_warmup",
                  "protocol_sha256": protocol_sha, "contains_labels": False, "runtime_only": True}
    input_sha = digest(input_core)
    input_package = {**input_core, "package_sha256": input_sha, "semantic_sha256": digest({"pack": catalog["control_pack_id"], "rows": public_rows})}
    label_core = {"schema_version": "blind_label_package_v0473_v1", "control_pack_id": catalog["control_pack_id"],
                  "label_schema_version": "network_blind_labels_v0473_v1", "class_contract": "network_classes_v2", "labels": labels,
                  "exclusions": [x["object_token"] for x in labels if x["warmup"]], "provenance": "v0473-blind-control-r1",
                  "created_at": "2026-07-30T00:00:00Z", "frozen": True, "unlocked": False, "access_audit": []}
    label_sha = digest(label_core)
    label_package = {**label_core, "package_sha256": label_sha, "semantic_sha256": digest([{"id": x["object_token"], "class": x["true_class"], "warmup": x["warmup"]} for x in labels])}
    commitment = {"schema_version": "label_commitment_v0473_v1", "commitment_id": "label-commitment-v0473-" + label_sha[:16],
                  "control_pack_id": catalog["control_pack_id"], "protocol_sha256": protocol_sha, "label_package_sha256": label_sha,
                  "label_semantic_sha256": label_package["semantic_sha256"], "custodian_role": "control_data_custodian",
                  "frozen": True, "unlocked": False, "created_before_inference": True, "commitment_sha256": digest({"label": label_sha, "protocol": protocol_sha})}
    runtime_write("inference/input-package.json", input_package)
    runtime_write("custodian/label-package.json", label_package)
    runtime_write("custodian/label-commitment.json", commitment)
    runtime_write("custodian/control-catalog.json", catalog)
    runtime_write("custodian/control-pack-metadata.json", metadata_pack)
    return input_package, label_package, commitment


def frame(public_rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame([x["features"] for x in public_rows], columns=feature_order())


def prediction_plan(control_pack_id: str, input_package: dict, protocol_sha: str) -> dict:
    core = {"schema_version": "blind_prediction_plan_v0473_v1", "prediction_plan_id": "prediction-plan-v0473-r1",
            "protocol_binding": protocol_sha, "control_pack_binding": control_pack_id, "input_package_sha256": input_package["package_sha256"],
            "active_candidate_binding": {"participant_id": ACTIVE_ID, "artifact_sha256": ACTIVE_ARTIFACT},
            "proposal_binding": {"participant_id": PROPOSAL_ID, "artifact_sha256": PROPOSAL_ARTIFACT, "model_semantic_sha256": PROPOSAL_SEMANTIC},
            "feature_contract": "network_features_v2", "feature_order": feature_order(), "class_contract": "network_classes_v2",
            "threshold_contracts": {"active": "frozen_v03154_threshold_contract", "proposal": "argmax_multiclass_v0472_r1"},
            "abstention_policy": "no_abstention_predeclared", "preprocessing_bindings": {"active": "frozen_v03154_preprocessing", "proposal": "canonical_float64_v0472"},
            "environment_profile": "local_offline_laboratory", "resource_limits": {"cpu_threads": 1, "memory_mib": 1536, "timeout_seconds": 240},
            "order_policy": "deterministic_counterbalanced_order", "output_contract": "blind_prediction_package_v0473_v1",
            "interruption_policy": "single_controlled_interruption_before_unlock", "recovery_policy": "resume_from_verified_object_boundary",
            "freeze_policy": "freeze_each_complete_package_before_unlock", "network": False, "shell": False, "frozen": True}
    return {**core, "plan_sha256": digest(core)}


def predict_active(x: pd.DataFrame) -> np.ndarray:
    bundle = load_verified(ROOT / "runtime/v0_3_15_4/v03154_candidate.joblib", ACTIVE_ARTIFACT, x)
    probabilities, _, _ = joint_probabilities(bundle, x)
    return np.asarray(CLASS_LIST)[np.argmax(probabilities, axis=1)]


def predict_proposal(x: pd.DataFrame) -> np.ndarray:
    model_path = ROOT / "runtime/lab_console/v0_4_7_2/models/train-v0472-full-a.joblib"
    return load_verified(model_path, PROPOSAL_ARTIFACT, x).predict(x)


def prediction_package(kind: str, participant_id: str, artifact_sha: str, model_semantic: str, rows: list[dict], predictions: np.ndarray,
                       input_package: dict, plan: dict, protocol_sha: str, execution_id: str) -> tuple[dict, list[dict]]:
    scored = [x for x in rows if not x["warmup"]]
    prediction_rows = [{"object_token": row["object_token"], "session_token": row["session_token"], "predicted_class": str(pred),
                        "abstained": False} for row, pred in zip(scored, predictions)]
    row_sha = digest(prediction_rows)
    core = {"schema_version": "blind_prediction_package_v0473_v1", "prediction_package_id": f"prediction-package-v0473-{kind}",
            "participant_kind": kind, "participant_id": participant_id, "artifact_sha256": artifact_sha, "model_semantic_sha256": model_semantic,
            "control_pack_id": input_package["control_pack_id"], "input_package_sha256": input_package["package_sha256"],
            "protocol_sha256": protocol_sha, "prediction_plan_sha256": plan["plan_sha256"], "feature_contract": "network_features_v2",
            "class_contract": "network_classes_v2", "threshold_contract": plan["threshold_contracts"]["active" if kind == "active_candidate" else "proposal"],
            "prediction_count": len(prediction_rows), "episode_count": len({x["session_token"] for x in prediction_rows}), "abstention_count": 0,
            "missing_prediction_count": 0, "duplicate_prediction_count": 0, "invalid_prediction_count": 0,
            "execution_identity": execution_id, "environment_snapshot": "python-" + platform.python_version(),
            "created_before_label_unlock": True, "labels_accessed": False, "prediction_rows_sha256": row_sha, "frozen": True}
    package = {**core, "package_sha256": digest(core), "semantic_sha256": digest({"participant": participant_id, "rows": prediction_rows})}
    runtime_write(f"inference/{kind}-prediction-rows.json", prediction_rows)
    runtime_write(f"inference/{kind}-prediction-package.json", package)
    return package, prediction_rows


def evaluate_participant(truth: np.ndarray, predicted: np.ndarray, scored_labels: list[dict], scored_rows: list[dict]) -> dict:
    if (set(truth) != set(CLASS_LIST) or set(predicted) - set(CLASS_LIST)
            or not len(scored_rows) == len(scored_labels) == len(truth) == len(predicted)):
        raise ValueError("unsupported_control_population")
    base = metrics(truth, predicted)
    precision, recall, f1, support = precision_recall_fscore_support(truth, predicted, labels=CLASS_LIST, zero_division=0)
    matrix = confusion_matrix(truth, predicted, labels=CLASS_LIST).tolist()
    by_session: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(scored_rows):
        by_session[row["session_token"]].append(index)
    true_attack_sessions = 0; predicted_attack_sessions = 0; detected_attack_sessions = 0; first_latencies: list[float] = []
    for session, indexes in by_session.items():
        session_truth = truth[indexes]; session_pred = predicted[indexes]
        true_attack = bool(np.any(session_truth != "benign")); pred_attack = bool(np.any(session_pred != "benign"))
        true_attack_sessions += int(true_attack); predicted_attack_sessions += int(pred_attack); detected_attack_sessions += int(true_attack and pred_attack)
        if true_attack and pred_attack:
            first = next((indexes[pos] for pos, value in enumerate(session_pred) if value != "benign"), indexes[-1])
            first_latencies.append(float(scored_rows[first]["time_offset_seconds"] - 24))
    episode_recall = detected_attack_sessions / true_attack_sessions if true_attack_sessions else None
    episode_precision = detected_attack_sessions / predicted_attack_sessions if predicted_attack_sessions else None
    scenario_support = dict(Counter(x["session_token"] for x in scored_labels))
    return {"accuracy": base["accuracy"], "benign_recall": base["benign_recall"], "false_positive_rate": base["fpr"],
            "attack_macro_recall": base["attack_macro_recall"], "attack_macro_f1": base["attack_macro_f1"],
            "worst_attack_recall": base["worst_attack_recall"], "per_class": {name: {"precision": float(precision[i]) if np.any(predicted == name) else None, "recall": float(recall[i]),
            "f1": float(f1[i]), "support": int(support[i])} for i, name in enumerate(CLASS_LIST)}, "confusion_matrix": {"labels": CLASS_LIST, "values": matrix},
            "class_support": dict(Counter(truth)), "scenario_support": scenario_support, "session_support": scenario_support,
            "episode_recall": episode_recall, "episode_precision": episode_precision,
            "first_detection_latency_seconds_mean": float(np.mean(first_latencies)) if first_latencies else None,
            "abstention_count": 0, "abstention_rate": 0.0, "missing_prediction_count": 0, "duplicate_prediction_count": 0,
            "invalid_prediction_count": 0, "excluded_window_count": 288}


def source_criterion_results(process: dict, active: dict, proposal: dict) -> list[dict]:
    """Повторно применяет доступные числовые критерии по имени, без автодопуска."""
    names = ("benign_recall", "false_positive_rate", "attack_macro_recall", "attack_macro_f1", "worst_attack_recall")
    blind = {"unresolved_critical_differences": process.get("unresolved_critical_difference_count")}
    for label, scores in (("active", active), ("proposal", proposal)):
        for name in names:
            key = "fpr" if name == "false_positive_rate" else name
            blind[f"{label}_{key}"] = scores.get(name)
    corrective = {name: proposal.get(name) for name in names}
    corrective["previous_failures_remaining"] = process.get("unresolved_previous_failure_count")
    upper_limits = {"active_fpr", "proposal_fpr", "false_positive_rate", "unresolved_critical_differences",
                    "previous_failures_remaining"}
    results = []
    for path, observations in (("v0_4_7/blind_acceptance_gate.json", blind),
                               ("v0_4_7_2/corrective_gate_result.json", corrective)):
        gate = json.loads((REPORT.parent / path).read_text(encoding="utf-8"))
        for source in gate["results"]:
            name = source["name"]
            value = observations.get(name)
            limit = source["threshold"]
            status = "NOT_ASSESSABLE"
            if type(value) in (float, int) and np.isfinite(value):
                passed = value <= limit if name in upper_limits else value >= limit
                status = "passed" if passed else "failed"
            results.append({"source": source["criterion_id"], "threshold": limit,
                            "observed": value, "status": status})
    return results


def main() -> int:
    participants = json.loads((REPORT / "evaluation_bundle.json").read_text(encoding="utf-8"))["participants"]
    record = json.loads((REPORT / "previous_failure_resolution_assessment.json").read_text(encoding="utf-8"))
    unresolved = sum(row["observed"] < row["required_threshold"] for row in record["assessments"])
    process = {"unresolved_critical_difference_count": unresolved, "unresolved_previous_failure_count": unresolved}
    criteria = source_criterion_results(process, participants["active_candidate"]["metrics"],
                                        participants["proposal"]["metrics"])
    return archive_status(REPORT, criteria)


if __name__ == "__main__":
    raise SystemExit(main())
