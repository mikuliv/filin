"""Диагностика архива 6771d36. Автоматический допуск и перезапись отчётов исключены."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

import joblib
from ml.experiments.v0_3_15_4.model_integrity import load_verified, ACTIVE_ARTIFACT_SHA
from lab_console.blind_validations import PROPOSAL_ARTIFACT_SHA
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

from ml.experiments.v0_3_15_4.candidate import CLASSES, joint_probabilities
from ml.experiments.v0_3_15_4.train_candidate import metrics

from tools.lab_console.historical_campaigns import archive_status

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "ml" / "reports" / "v0_4_7_2"
RUNTIME = ROOT / "runtime" / "lab_console" / "v0_4_7_2"
START = "fe5252f4293b61f5c32de4deb7a4e43c3f50462a"
ACTIVE_ID = "v03154:65a3dd912d845bc1"
OLD_ID = "proposal:v046:9d93cdc53689b0f5"
OLD_PACK = "blind-pack:v047:01c5f40ba48a9944"
CLASS_LIST = list(CLASSES)


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def feature_order() -> list[str]:
    recipe = json.loads((ROOT / "ml/reports/v0_4_6/frozen_recipe.json").read_text(encoding="utf-8"))
    return list(recipe["feature_order"])


def class_center(class_name: str) -> dict[str, float]:
    base = {name: 0.2 for name in feature_order()}
    base.update({"bytes_per_flow": 240.0, "bytes_per_flow_to_rolling_median": 1.0, "connection_completion_rate": .95,
                 "events_per_second": 8.0, "flows_per_second": 4.0, "packets_per_flow": 7.0,
                 "orig_bytes_per_flow": 120.0, "resp_bytes_per_flow": 120.0, "response_bytes_share": .5,
                 "tcp_flow_share": .9, "udp_flow_share": .1, "target_responsiveness_ratio": .95,
                 "success_response_share": .95, "periodicity_stability": .2, "unique_destinations_per_flow": .5})
    if class_name == "benign":
        base.update({"connection_completion_rate": .995, "failed_connection_rate": .005, "http_method_diversity": .35,
                     "http_requests_per_flow": .7, "unique_destinations_per_flow": .4, "periodicity_stability": .15})
    elif class_name == "auth_failures":
        base.update({"connection_completion_rate": .25, "failed_connection_rate": .8, "failed_connections_per_second": 18.0,
                     "consecutive_high_failure_windows": 9.0, "failed_then_successful_connection_rate": .08})
    elif class_name == "beacon":
        base.update({"periodicity_stability": .98, "request_spacing_cv": .04, "long_lived_flow_share": .85,
                     "long_lived_flow_persistence": .9, "events_per_second": 2.0, "unique_destinations_per_flow": .12})
    elif class_name == "low_rate_dos":
        base.update({"events_per_second": 55.0, "flows_per_second": 28.0, "consecutive_high_flow_windows": 12.0,
                     "rolling_activity_slope": 4.0, "target_responsiveness_ratio": .35, "connection_completion_rate": .45})
    elif class_name == "port_scan":
        base.update({"unique_destinations_per_flow": 18.0, "unique_services_per_flow": 12.0, "flows_per_second": 22.0,
                     "destination_set_jaccard_change": .95, "connection_completion_rate": .4, "packets_per_flow": 2.0})
    elif class_name == "web_probe":
        base.update({"http_method_diversity": .95, "http_requests_per_flow": 8.0, "http_response_status_entropy": .92,
                     "unique_services_per_flow": 4.0, "request_spacing_cv": .75, "success_response_share": .25,
                     "connection_completion_rate": .82})
    return base


def generate_data() -> tuple[list[dict], dict, dict]:
    order = feature_order()
    rows: list[dict] = []
    sessions: list[dict] = []
    role_by_index = {0: "training", 1: "training", 2: "training", 3: "training", 4: "calibration", 5: "development_validation", 6: "internal_screening", 7: "internal_screening"}
    for class_index, class_name in enumerate(CLASS_LIST):
        center = class_center(class_name)
        for variant in range(8):
            seed = 472000 + class_index * 100 + variant
            rng = np.random.default_rng(seed)
            session_id = f"corr472-{class_name.replace('_', '-')}-{variant+1:02d}"
            scenario_id = f"scenario-v0472-{class_name.replace('_', '-')}-{variant+1:02d}"
            role = role_by_index[variant]
            sessions.append({"session_id": session_id, "scenario_id": scenario_id, "seed": seed, "class": class_name, "role": role,
                             "object_count": 120, "temporal_structure": f"phase-{variant+1}", "network_structure": f"topology-{class_index+1}-{variant+1}"})
            for index in range(120):
                features = {}
                for position, name in enumerate(order):
                    value = float(center[name])
                    scale = max(abs(value) * .025, .002)
                    candidate = value + float(rng.normal(0, scale)) + (variant + 1) * 1e-5 + index * 1e-7
                    if name in {"connection_completion_rate", "failed_connection_rate", "failed_then_successful_connection_rate", "long_lived_flow_share", "long_lived_flow_persistence", "orig_packet_share", "periodicity_stability", "response_bytes_share", "response_direction_balance", "retry_recovery_rate", "service_availability_recovery_evidence", "success_response_share", "target_responsiveness_ratio", "tcp_flow_share", "udp_flow_share"}:
                        candidate = min(1.0, max(0.0, candidate))
                    features[name] = candidate
                object_id = f"obj-v0472-{class_index:02d}-{variant:02d}-{index:03d}"
                rows.append({"object_id": object_id, "capture_id": f"capture-v0472-{class_index:02d}-{variant:02d}-{index:03d}",
                             "session_id": session_id, "scenario_id": scenario_id, "seed": seed, "role": role,
                             "time_offset_seconds": index * 3, "true_class": class_name, "features": features})
    data_semantic = digest([{"session_id": x["session_id"], "scenario_id": x["scenario_id"], "seed": x["seed"], "role": x["role"]} for x in sessions] + [{"id": x["object_id"], "features": x["features"]} for x in rows])
    catalog = {"schema_version": "corrective_development_data_catalog_v1", "catalog_id": "corrective-data:v0472:" + data_semantic[:16],
               "source_kind": "locally_generated_synthetic_network_features", "generator_namespace": "v0472-corrective-r1",
               "session_count": len(sessions), "object_count": len(rows), "class_support": dict(Counter(x["true_class"] for x in rows)),
               "sessions": sessions, "feature_contract": "network_features_v2", "class_contract": "network_classes_v2",
               "real_data_input_count": 0, "personal_data_input_count": 0, "organization_data_input_count": 0,
               "license_status": "separate_license_required", "distribution_allowed": False, "runtime_only": True,
               "content_semantic_sha256": data_semantic, "provenance_status": "verified"}
    plan = {"schema_version": "corrective_data_generation_plan_v1", "plan_id": "generation-v0472-r1", "frozen": True,
            "class_variant_count": 8, "objects_per_session": 120, "session_count": 48, "object_count": 5760,
            "seed_range": [472000, 472507], "problem_groups": ["web_probe", "beacon", "benign_hard_negative"],
            "parameter_diversity": "eight_predeclared_variants_per_class", "temporal_diversity": "eight_phase_profiles",
            "network_diversity": "class_and_variant_specific_topologies", "selection_by_metric": False}
    return rows, catalog, plan


def write_runtime_data(rows: list[dict], catalog: dict, plan: dict) -> None:
    if RUNTIME.exists():
        raise FileExistsError(RUNTIME)
    (RUNTIME / "data").mkdir(parents=True)
    (RUNTIME / "models").mkdir(parents=True)
    (RUNTIME / "state").mkdir(parents=True)
    development = [x for x in rows if x["role"] != "internal_screening"]
    screening_features = [{k: v for k, v in x.items() if k != "true_class"} for x in rows if x["role"] == "internal_screening"]
    screening_labels = [{"object_id": x["object_id"], "true_class": x["true_class"]} for x in rows if x["role"] == "internal_screening"]
    for name, payload in (("development.json", development), ("sealed-internal-screening-features.json", screening_features),
                          ("sealed-internal-screening-labels.json", screening_labels), ("catalog.json", catalog), ("generation-plan.json", plan)):
        (RUNTIME / "data" / name).write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def split_manifest(catalog: dict) -> dict:
    by_role = {role: sorted(x["session_id"] for x in catalog["sessions"] if x["role"] == role)
               for role in ("training", "calibration", "development_validation", "internal_screening")}
    core = {"schema_version": "corrective_candidate_split_v1", "split_id": "split-v0472-session-r1", "grouping_key": "session_id",
            "split_policy": "whole_session_predeclared_variant", "seed": 472019, "source_catalog_id": catalog["catalog_id"],
            "training_groups": by_role["training"], "calibration_groups": by_role["calibration"],
            "development_validation_groups": by_role["development_validation"], "internal_screening_groups": by_role["internal_screening"],
            "group_counts": {k: len(v) for k, v in by_role.items()}, "row_counts": {"training": 2880, "calibration": 720, "development_validation": 720, "internal_screening": 1440},
            "overlap_count": 0, "row_random_split": False, "created_before_training": True, "frozen": True}
    core["split_sha256"] = digest(core)
    return core


def isolation(rows: list[dict], catalog: dict) -> dict:
    paths = sorted((ROOT / "runtime/lab_console/v0_4_7/validations").glob("blind-*/inference/input-package.json"))
    previous = [row for path in paths for row in json.loads(path.read_text(encoding="utf-8"))["rows"]]
    observed = {}
    if previous and rows:
        for name in ("session", "capture", "object"):
            values = {row[name + "_id"] for row in rows if row.get(name + "_id")}
            old = {row[name + "_token"] for row in previous if row.get(name + "_token")}
            if values and old:
                observed[name + "_id"] = len(values & old)
        old_features = {digest(row["features"]) for row in previous if row.get("features")}
        features = {digest(row["features"]) for row in rows if row.get("features")}
        if old_features and features:
            observed["normalized_row"] = len(features & old_features)
    # Отсутствие совпадений в раскрытом v0.4.7 не исключает пересечения с v0.4.6.
    checks = []
    for name in ("sha256", "semantic_sha256", "session_id", "capture_id", "object_id", "scenario_id",
                 "generator_seed", "normalized_row", "temporal_sequence", "network_structure",
                 "derived_copy", "scenario_parameters"):
        count = observed.get(name)
        checks.append({"domain": name, "overlap_count": count,
                       "status": "failed" if count else "NOT_ASSESSABLE"})
    return {"checks": checks, "compared_package_count": len(paths), "new_object_count": len(rows),
            "new_session_count": len(catalog["sessions"]),
            "status": "failed" if any(observed.values()) else "NOT_ASSESSABLE"}


def recipe(split: dict) -> dict:
    core = {"schema_version": "corrective_training_recipe_v1", "recipe_id": "hgb-corrective-v0472-r1", "recipe_version": 1,
            "source_corrective_action_ids": ["action-expand-web-probe", "action-rebalance", "action-hard-negatives", "action-recipe", "action-preserve-contract", "action-generator-audit", "action-preserve-threshold"],
            "estimator_family": "HistGradientBoostingClassifier", "estimator_parameters": {"learning_rate": .08, "max_iter": 64, "max_leaf_nodes": 31, "min_samples_leaf": 18, "l2_regularization": .8, "random_state": 472021},
            "preprocessing": ["canonical_feature_order", "float64_finite_validation"], "feature_contract": "network_features_v2", "feature_order": feature_order(),
            "class_contract": "network_classes_v2", "missing_value_policy": "reject_nonfinite", "class_balance_policy": "balanced_by_predeclared_session_count",
            "threshold_policy": "argmax_multiclass_v0472_r1", "abstention_policy": "no_abstention_predeclared", "random_seed_policy": "fixed_472021",
            "split_binding": split["split_sha256"], "resource_limits": {"cpu_threads": 1, "memory_mib": 1536, "output_bytes": 10000000},
            "timeout_seconds": 180, "deterministic_settings": {"random_state": 472021, "omp_num_threads": 1}, "output_format": "trusted_joblib_runtime_only",
            "semantic_fingerprint_method": "parameters_structure_predictions_v1", "automatic_search": False, "frozen": True, "laboratory_only": True}
    core["recipe_sha256"] = digest(core)
    return core


def frame(rows: list[dict]) -> tuple[pd.DataFrame, np.ndarray]:
    return pd.DataFrame([x["features"] for x in rows], columns=feature_order()), np.asarray([x["true_class"] for x in rows])


def fit_once(rows: list[dict], recipe_value: dict, execution_id: str) -> tuple[dict, HistGradientBoostingClassifier]:
    train_rows = [x for x in rows if x["role"] == "training"]
    validation_rows = [x for x in rows if x["role"] == "development_validation"]
    x_train, y_train = frame(train_rows); x_val, _ = frame(validation_rows)
    model = HistGradientBoostingClassifier(**recipe_value["estimator_parameters"])
    model.fit(x_train, y_train)
    predictions = model.predict(x_val)
    semantic_core = {"classes": list(model.classes_), "parameters": recipe_value["estimator_parameters"], "n_iter": int(model.n_iter_),
                     "validation_predictions": list(predictions), "feature_order": feature_order()}
    semantic_sha = digest(semantic_core)
    artifact = RUNTIME / "models" / f"{execution_id}.joblib"
    joblib.dump(model, artifact, compress=3)
    record = {"schema_version": "corrective_training_record_v1", "execution_id": execution_id, "training_semantic_id": "tsem-v0472-" + digest({"recipe": recipe_value["recipe_sha256"], "split": recipe_value["split_binding"]}),
              "status": "completed", "recipe_sha256": recipe_value["recipe_sha256"], "split_sha256": recipe_value["split_binding"],
              "model_artifact_sha256": file_sha(artifact), "model_semantic_sha256": semantic_sha,
              "reproducibility_predictions_sha256": hashlib.sha256("\n".join(predictions).encode()).hexdigest(),
              "artifact_relative_locator": f"models/{execution_id}.joblib", "network": False, "shell": False, "recovered": execution_id.endswith("recovered")}
    return record, model


def screening_metrics(model, rows: list[dict]) -> tuple[dict, np.ndarray, np.ndarray]:
    screening = [x for x in rows if x["role"] == "internal_screening"]
    x, truth = frame(screening)
    pred = model.predict(x)
    return metrics(truth, pred), truth, pred


def participant_metrics(model_kind: str, rows: list[dict]) -> tuple[dict, np.ndarray]:
    screening = [x for x in rows if x["role"] == "internal_screening"]
    x, truth = frame(screening)
    if model_kind == "active":
        bundle = load_verified(ROOT / "runtime/v0_3_15_4/v03154_candidate.joblib", ACTIVE_ARTIFACT_SHA, x)
        probabilities, _, _ = joint_probabilities(bundle, x)
        pred = np.asarray(CLASS_LIST)[np.argmax(probabilities, axis=1)]
    else:
        paths = sorted((ROOT / "runtime/lab_console/v0_4_6/proposals").glob("prop-*/artifacts/*.joblib"))
        paths = [p for p in paths if file_sha(p) == PROPOSAL_ARTIFACT_SHA]
        if not paths:
            raise RuntimeError("old_proposal_runtime_artifact_missing")
        pred = load_verified(paths[0], PROPOSAL_ARTIFACT_SHA, x).predict(x)
    return metrics(truth, pred), pred


def metric_projection(value: dict) -> dict:
    return {key: value[key] for key in ("accuracy", "benign_recall", "fpr", "attack_macro_recall", "attack_macro_f1", "worst_attack_recall", "per_class_recall")}


def main() -> int:
    return archive_status(REPORT)


if __name__ == "__main__":
    raise SystemExit(main())
