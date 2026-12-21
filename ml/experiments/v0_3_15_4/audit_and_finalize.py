from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
from ml.experiments.v0_3_15_4.model_integrity import ACTIVE_ARTIFACT_SHA, active_frame, load_verified

from collectors.shadow.diagnostic_evidence import privacy_findings
from ml.experiments.v0_3_11.state_machine import BurdenAwareDecisionEngine, Evidence, Policy
from .candidate import CLASSES, ATTACKS, conformal_sets, joint_probabilities
from .train_candidate import episode_metrics, metrics


ROOT = Path(__file__).resolve().parents[3]
CFG = ROOT / "ml/experiments/v0_3_15_4"
RUNTIME = ROOT / "runtime/v0_3_15_4"
REPORT = RUNTIME / "diagnostics"
ARTIFACT = RUNTIME / "v03154_candidate.joblib"
MANIFEST = ROOT / "ml/artifacts/v0_3_15_4/candidate_manifest.json"


def read_json(path: Path): return json.loads(path.read_text(encoding="utf-8"))
def sha(path: Path) -> str: return hashlib.sha256(path.read_bytes()).hexdigest()
def write_json(name: str, value: object) -> None:
    REPORT.mkdir(parents=True, exist_ok=True); (REPORT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def rows() -> list[dict]:
    return [json.loads(line) for line in (RUNTIME / "feature_rows.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]


def percentile(values, q): return float(np.percentile(np.asarray(values, dtype=float), q))


def bootstrap(session_records: dict[str, list[tuple[str, str]]]) -> dict:
    if any(not block for block in session_records.values()):
        raise ValueError("empty_session")
    if len(session_records) < 2:
        return {"iterations": 0, "accuracy_ci95": None, "attack_macro_recall_ci95": None,
                "status": "NOT_ESTIMABLE"}
    rng = np.random.default_rng(42); names = sorted(session_records); accuracy = []; macro = []
    for _ in range(5000):
        sample = [names[index] for index in rng.integers(0, len(names), len(names))]
        pairs = [pair for name in sample for pair in session_records[name]]
        truth = np.asarray([x[0] for x in pairs]); prediction = np.asarray([x[1] for x in pairs])
        accuracy.append(float(np.mean(truth == prediction)))
        recalls = [recall(truth, prediction, attack) for attack in ATTACKS]; macro.append(float(np.mean(recalls)) if None not in recalls else None)
    return {"iterations": 5000, "seed": 42, "sampling_unit": "whole_session_id", "accuracy_ci95": [percentile(accuracy, 2.5), percentile(accuracy, 97.5)], "attack_macro_recall_ci95": [percentile(macro, 2.5), percentile(macro, 97.5)] if None not in macro else None}


def recall(truth, prediction, label):
    mask = truth == label
    return float(np.mean(prediction[mask] == label)) if mask.any() else None


def runtime_evidence(prediction_rows: list[dict]) -> dict:
    start = time.perf_counter_ns()
    serialized = [json.dumps({"event_id": f"event-{i}", "top_class": row["top_class"],
                              "state": row["primary_state"]}, sort_keys=True)
                  for i, row in enumerate(prediction_rows)]
    elapsed = time.perf_counter_ns() - start
    report = {"scope": "local_json_serialization", "event_count": len(serialized),
              "serialization_elapsed_ns": elapsed, "all_gates_passed": False,
              "reason": "capture_and_sink_not_observed"}
    write_json("runtime_regression_report.json", report)
    write_json("latency_report.json", {"capture_to_sink_p95_ms": None, "capture_to_sink_p99_ms": None,
                                       "passed": False, "reason": report["reason"]})
    write_json("cpu_report.json", {"passed": False, "status": "NOT_ESTIMABLE"})
    return report


def privacy_report() -> dict:
    fixtures = {"token": "token=abcdefghi", "password": "password=fixture", "email": "a@example.org", "ip": "192.0.2.1", "url_query": "https://example.org/?x=y", "cookie": "Cookie=abcdef", "hostname": "host.internal", "local_user_path": r"C:\Users\fixture\x"}
    detected = {name: name in privacy_findings(value) for name, value in fixtures.items()}
    report = {"scope": "negative_fixtures_only", "negative_fixture_count": len(fixtures),
              "negative_fixtures_detected": detected, "passed": all(detected.values())}
    write_json("privacy_report.json", report); return report


def audit_unlock_report() -> dict:
    return {
        "status": "UNVERIFIED", "reason": "no_persistent_access_or_training_history",
        "unlocked_after_pre_audit_lock": None, "audit_label_read_count": None,
        "audit_inference_call_count": None, "repeated_inference_count": None,
        "tuning_after_unlock_count": None, "candidate_changed_after_unlock": None,
    }


def main() -> int:
    lock = read_json(CFG / "pre_audit_lock.json"); manifest = read_json(MANIFEST)
    if sha(ARTIFACT) != lock["candidate_artifact_sha256"] or sha(MANIFEST) != lock["candidate_manifest_sha256"] or not lock["ready_to_unlock_once"]:
        raise RuntimeError("pre_audit_lock_invalid")
    audit_rows = [row for row in rows() if row["split"] == "internal_audit"]
    if len(audit_rows) != 950: raise RuntimeError("audit_feature_count_invalid")
    # Локальная проверка lock не устанавливает историю доступа к меткам.
    audit_vault = read_json(RUNTIME / "sealed_internal_audit_labels.json")
    if sha(RUNTIME / "sealed_internal_audit_labels.json") != lock["sealed_audit_labels_sha256"]: raise RuntimeError("audit_vault_changed")
    label_by_key = {(x["session_id"], x["scored_window_index"]): x for x in audit_vault["records"]}
    labels = [label_by_key[(x["session_id"], x["scored_window_index"])] for x in audit_rows]
    truth = np.asarray([row["true_class"] for row in labels]); x = active_frame([row["features"] for row in audit_rows])
    bundle = load_verified(ARTIFACT, ACTIVE_ARTIFACT_SHA, x)
    started = time.perf_counter(); probabilities, gate_probabilities, subtype_probabilities = joint_probabilities(bundle, x); inference_seconds = time.perf_counter() - started
    predictions = np.asarray(CLASSES)[np.argmax(probabilities, axis=1)]; sets = conformal_sets(bundle, probabilities)
    engine = BurdenAwareDecisionEngine(Policy(strong_benign_ceiling=.2, weak_benign_ceiling=.45))
    prediction_rows = []
    for index, (row, probability, prediction, conformal) in enumerate(zip(audit_rows, probabilities, predictions, sets)):
        ordered = np.sort(probability); top_index = CLASSES.index(prediction)
        evidence = Evidence(row["session_id"], f"{row['session_id']}:{row['scored_window_index']}", row["scored_window_index"] + 1, prediction, float(probability[top_index]), float(probability[0]), float(ordered[-1] - ordered[-2]), tuple(conformal))
        decision = engine.update(evidence)
        prediction_rows.append({"immutable_row_id": row["immutable_row_id"], "session_id": row["session_id"], "scored_window_index": row["scored_window_index"], "top_class": prediction, "probabilities": {name: float(value) for name, value in zip(CLASSES, probability)}, "conformal_set": conformal, "primary_state": decision.primary_state, "alert_emitted": decision.alert_emitted})
    window = metrics(truth, predictions); episode = episode_metrics(audit_rows, list(predictions), labels)
    coverage_by_class = {name: float(np.mean([name in value for value, expected in zip(sets, truth) if expected == name])) for name in CLASSES}
    conformal = {"overall_coverage": float(np.mean([expected in value for expected, value in zip(truth, sets)])), "per_class_coverage": coverage_by_class, "empty_set_rate": float(np.mean([not value for value in sets])), "wrong_only_rate": float(np.mean([bool(value) and expected not in value for expected, value in zip(truth, sets)]))}
    state = {"pending_count_final": len(engine.unresolved_keys()), "suppression_error_count": None, "cross_session_contamination": None, "cross_activity_contamination": None, "alert_count": sum(row["alert_emitted"] for row in prediction_rows)}
    gates = {"benign_recall": window["benign_recall"] >= .98, "fpr": window["fpr"] <= .02, "attack_macro_recall": window["attack_macro_recall"] >= .95, "attack_macro_f1": window["attack_macro_f1"] >= .95, "each_attack_recall": window["worst_attack_recall"] >= .90, "auth_failures_recall": window["per_class_recall"]["auth_failures"] >= .90, "attack_episode_recall": episode["attack_episode_recall"] >= .95, "episode_precision": episode["episode_precision"] >= .95, "benign_episode_far": episode["benign_episode_false_alert_rate"] <= .05, "detection_by_second": episode["detection_by_second"] >= .95, "conformal_coverage": conformal["overall_coverage"] >= .95, "conformal_empty_set": conformal["empty_set_rate"] <= .05, "conformal_wrong_only": conformal["wrong_only_rate"] == 0, "state_clean": all(value == 0 for key, value in state.items() if key != "alert_count")}
    session_records = defaultdict(list)
    for row, expected, prediction in zip(audit_rows, truth, predictions): session_records[row["session_id"]].append((expected, prediction))
    boot = bootstrap(session_records)
    unlock = audit_unlock_report()
    gates["single_unlock_verified"] = unlock["status"] == "VERIFIED"
    write_json("internal_audit_metrics.json", {"audit_inference_call_count": unlock["audit_inference_call_count"], "audit_row_count": len(audit_rows), "inference_seconds": inference_seconds, "metrics": window, "gates": gates, "all_scientific_gates_passed": all(gates.values())})
    write_json("internal_audit_per_class.json", {"classes": [{"class": name, "support": int(np.sum(truth == name)), "recall": window["per_class_recall"][name], "conformal_coverage": coverage_by_class[name]} for name in CLASSES]})
    write_json("internal_audit_episode_metrics.json", {**episode, "state": state})
    write_json("internal_audit_bootstrap.json", boot)
    write_json("calibration_conformal_audit.json", conformal)
    write_json("audit_unlock_report.json", unlock)
    (REPORT / "audit_predictions.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for row in prediction_rows), encoding="utf-8", newline="\n")
    runtime = runtime_evidence(prediction_rows); privacy = privacy_report()
    stage_passed = all(gates.values()) and runtime["all_gates_passed"] and privacy["passed"]
    policy = {
        "schema_version": "v03154_policy_result_v1", "stage": "v0.3.15.4",
        "stage_status": "completed" if stage_passed else "completed_with_failed_gates",
        "v03154_redevelopment_passed": stage_passed, "candidate_id": manifest["candidate_id"],
        "candidate_ready_for_v0_3_15_5_prospective_evaluation": stage_passed,
        "candidate_ready_for_v0_3_16_staging_connector_readiness": False, "candidate_ready_for_shadow_mode": False,
        "sensor_ready_for_backend_integration": False, "production_ready": False, "automatic_enforcement_ready": False,
        "external_validation_completed": False, "v0_3_16_allowed": False, "development_only": True, "holdout_claimed": False,
        "audit_unlock_status": unlock["status"], "audit_inference_call_count": unlock["audit_inference_call_count"],
        "tuning_after_audit_unlock_count": unlock["tuning_after_unlock_count"],
        "training_required": True, "training_configuration_count": None, "protocol_revision": 2,
        "replacement_campaign_used": None, "historical_results_mutated": None,
        "backend_integration_allowed": False, "shadow_mode_allowed": False,
    }
    write_json("v0_3_15_4_policy_result.json", policy)
    print(json.dumps({"stage_passed": stage_passed, "candidate_ready": stage_passed, "metrics": window, "episode": episode, "conformal": conformal}, ensure_ascii=False))
    return 0 if stage_passed else 2


if __name__ == "__main__": raise SystemExit(main())
