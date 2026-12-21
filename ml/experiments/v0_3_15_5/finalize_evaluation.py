from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
from scipy.spatial.distance import jensenshannon
from scipy.stats import wasserstein_distance
from sklearn.metrics import confusion_matrix, log_loss

from collectors.shadow.diagnostic_evidence import capture_synthetic_ack
from collectors.shadow.schema_validator import validate as validate_event

ROOT = Path(__file__).resolve().parents[3]
RUNTIME = ROOT / "runtime/v0_3_15_5"
REPORT = ROOT / "ml/reports/v0_3_15_5"
CLASSES = ["benign", "auth_failures", "beacon", "low_rate_dos", "port_scan", "web_probe"]
ATTACKS = CLASSES[1:]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write(name: str, value: object) -> None:
    destination = RUNTIME / "diagnostics"
    destination.mkdir(parents=True, exist_ok=True)
    (destination / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def class_metrics(truth: np.ndarray, prediction: np.ndarray) -> dict:
    if not len(truth) or (set(truth) | set(prediction)) - set(CLASSES):
        raise ValueError("invalid_class_observations")
    matrix = confusion_matrix(truth, prediction, labels=CLASSES)
    classes = {}
    for i, name in enumerate(CLASSES):
        n = int(matrix[i].sum())
        m = int(matrix[:, i].sum())
        hits = int(matrix[i, i])
        classes[name] = {"precision": hits / m if m else None, "recall": hits / n if n else None,
                         "f1": 2 * hits / (m + n) if m + n else None, "support": n}

    def macro(metric, names):
        scores = [classes[name][metric] for name in names]
        if None in scores or any(not classes[name]["support"] for name in names):
            return None
        return sum(scores) / len(names)

    benign = classes["benign"]["recall"]
    return {"accuracy": float(matrix.trace() / matrix.sum()), "balanced_accuracy": macro("recall", CLASSES),
            "macro_precision": macro("precision", CLASSES), "macro_recall": macro("recall", CLASSES),
            "macro_f1": macro("f1", CLASSES), "benign_recall": benign,
            "weighted_f1": sum(c["support"] * c["f1"] for c in classes.values() if c["support"]) / len(truth),
            "fpr": 1 - benign if benign is not None else None,
            "attack_macro_recall": macro("recall", ATTACKS), "attack_macro_f1": macro("f1", ATTACKS),
            "confusion_matrix": matrix.tolist(), "class_order": CLASSES, "per_class": classes}


def conformal_passed(overall, by_class, empty, wrong):
    return (overall >= .95 and empty <= .05 and wrong == 0
            and all(by_class.get(name) is not None and by_class[name] >= .90 for name in ATTACKS))


def ece(probabilities: np.ndarray, truth_index: np.ndarray, bins: int = 15) -> float:
    confidence = probabilities.max(axis=1); predicted = probabilities.argmax(axis=1); total = 0.0
    for lower in np.linspace(0, 1, bins + 1)[:-1]:
        upper = lower + 1 / bins; mask = (confidence >= lower) & (confidence < upper if upper < 1 else confidence <= upper)
        if mask.any(): total += float(mask.mean()) * abs(float((predicted[mask] == truth_index[mask]).mean()) - float(confidence[mask].mean()))
    return total


def bootstrap(session_matrices: dict, episodes: list[dict], conformal_counts: dict) -> dict:
    """Пересчитывает показатели на одних и тех же выборках целых сессий.

    Матрица хранит счётчики (истина, прогноз) в порядке CLASSES. Для множеств
    нужны числа покрытых и пустых окон по сессиям. Итоговой доли недостаточно.
    """
    names = sorted(session_matrices)
    if not names or set(conformal_counts) - set(names):
        raise ValueError("invalid_session_coverage")
    matrices = np.asarray([session_matrices[name] for name in names])
    if (matrices.shape != (len(names), len(CLASSES), len(CLASSES))
            or matrices.dtype.kind not in "iu" or np.any(matrices < 0)
            or np.any(matrices.sum(axis=(1, 2)) == 0)):
        raise ValueError("invalid_session_matrix")
    # Строка 0 содержит исходную выборку. Повтор сессии учитывает все её эпизоды.
    draws = np.random.default_rng(42).integers(len(names), size=(5000, len(names)))
    weights = np.vstack([np.ones(len(names), dtype=int),
                         *[np.bincount(draw, minlength=len(names)) for draw in draws]])
    tables = np.einsum("bs,sij->bij", weights, matrices)
    true = tables.sum(axis=2)
    predicted = tables.sum(axis=1)
    total = true.sum(axis=1)
    hits = np.diagonal(tables, axis1=1, axis2=2)

    def ratio(a, b):
        return np.divide(a, b, where=b != 0, out=np.full(b.shape, np.nan))

    recall = ratio(hits, true)
    f1 = ratio(2 * hits, true + predicted)
    attack = true[:, 1:] > 0
    # В бинарном разрезе все ненормальные классы считаются одной группой.
    binary_hits = tables[:, 1:, 1:].sum(axis=(1, 2))
    true_attacks = total - true[:, 0]
    predicted_attacks = total - predicted[:, 0]
    values = {
        "binary_recall": ratio(binary_hits, true_attacks),
        "binary_precision": ratio(binary_hits, predicted_attacks),
        "binary_f1": ratio(2 * binary_hits, true_attacks + predicted_attacks),
        "accuracy": hits.sum(axis=1) / total,
        "balanced_accuracy": recall.mean(axis=1),
        "macro_precision": np.where((true > 0).all(axis=1), ratio(hits, predicted).mean(axis=1), np.nan),
        "macro_f1": np.where((true > 0).all(axis=1), f1.mean(axis=1), np.nan),
        "attack_macro_recall": recall[:, 1:].mean(axis=1),
        "attack_macro_f1": np.where(attack.all(axis=1), f1[:, 1:].mean(axis=1), np.nan),
        "auth_failures_recall": recall[:, CLASSES.index("auth_failures")],
        "specificity": recall[:, 0],
        "fpr": ratio(true[:, 0] - hits[:, 0], true[:, 0]),
    }
    for key, scores in (("recall", recall), ("f1", f1)):
        sums = np.where(attack, scores[:, 1:], 0).sum(axis=1)
        values["observed_attack_macro_" + key] = ratio(sums, attack.sum(axis=1))

    counts = {name: Counter() for name in names}
    for row in episodes:
        kind, first, alerts = row["kind"], row["first_alert_window"], row["alert_count"]
        if (row["session_id"] not in counts or kind not in {"attack", "benign"}
                or type(alerts) is not int or alerts < 0 or (alerts == 0) != (first is None)
                or (first is not None and (type(first) is not int or first < 1))):
            raise ValueError("invalid_episode")
        count = counts[row["session_id"]]
        count[kind] += 1
        count[kind + "_alerts"] += alerts
        count[kind + "_detected"] += alerts > 0
        count["early"] += kind == "attack" and first is not None and first <= 2

    def sampled(key):
        return weights @ np.array([counts[name][key] for name in names])

    values["attack_episode_recall"] = ratio(sampled("attack_detected"), sampled("attack"))
    values["benign_episode_far"] = ratio(sampled("benign_detected"), sampled("benign"))
    values["detection_by_second_window"] = ratio(sampled("early"), sampled("attack"))
    alerts = sampled("attack_alerts")
    values["episode_alert_precision"] = ratio(alerts, alerts + sampled("benign_alerts"))
    for name, (covered, empty) in conformal_counts.items():
        if (type(covered) is not int or type(empty) is not int or min(covered, empty) < 0
                or covered + empty > np.sum(session_matrices[name])):
            raise ValueError("invalid_conformal_counts")
    for index, key in enumerate(("conformal_coverage", "empty_set_rate")):
        values[key] = (weights @ [conformal_counts[name][index] for name in names] / total
                       if len(conformal_counts) == len(names) else np.full(len(total), np.nan))

    intervals = {}
    for key, scores in values.items():
        estimate = float(scores[0]) if np.isfinite(scores[0]) else None
        valid = int(np.isfinite(scores[1:]).sum())
        # Не исключаем молча повторы с отсутствующим знаменателем.
        ci = None
        if len(names) > 1 and valid == len(draws) and estimate is not None:
            ci = np.percentile(scores[1:], [2.5, 97.5]).tolist()
        intervals[key] = {"estimate": estimate, "ci95": ci, "defined_resamples": valid}
    return {"iterations": len(draws), "seed": 42, "sampling_unit": "session_id",
            "session_count": len(names), "intervals": intervals}


def drift(feature_rows: list[dict]) -> dict:
    old = rows(ROOT / "runtime/v0_3_15_4/feature_rows.jsonl")
    names = list(feature_rows[0]["features"]); current = np.asarray([[r["features"][n] for n in names] for r in feature_rows], float)
    reference = np.asarray([[r["features"][n] for n in names] for r in old], float)
    metrics = []
    for i, name in enumerate(names):
        a, b = reference[:, i], current[:, i]
        missing_rate = float(np.mean(~np.isfinite(b)))
        a, b = a[np.isfinite(a)], b[np.isfinite(b)]
        if not len(a) or not len(b):
            raise ValueError(f"no finite observations for {name}")
        edges = np.unique(np.quantile(np.concatenate([a, b]), np.linspace(0, 1, 11)))
        if len(edges) < 2: psi = js = 0.0
        else:
            ah = np.histogram(a, bins=edges)[0].astype(float) + 1e-9; bh = np.histogram(b, bins=edges)[0].astype(float) + 1e-9
            ap, bp = ah / ah.sum(), bh / bh.sum(); psi = float(np.sum((bp-ap)*np.log(bp/ap))); js = float(jensenshannon(ap, bp) ** 2)
        metrics.append({"feature": name, "psi": psi, "jensen_shannon": js, "wasserstein": float(wasserstein_distance(a, b)),
                        "holdout_missing_rate": missing_rate, "holdout_zero_rate": float(np.mean(b == 0))})
    return {"schema_version": "v03155_drift_v1", "post_label_only": True, "used_for_tuning": False,
            "reference_rows": len(old), "holdout_rows": len(feature_rows), "feature_metrics": metrics,
            "class_specific_shift_completed": False, "session_group_shift_completed": False}


def main() -> int:
    prelock = load(REPORT / "pre_label_trial_lock.json")
    if not prelock["ready_for_single_label_unlock"] or sha(RUNTIME / "candidate_predictions.jsonl") != prelock["immutable_candidate_predictions_sha256"]:
        raise RuntimeError("pre_label_lock_invalid")
    predictions = rows(RUNTIME / "candidate_predictions.jsonl")
    vault_path = RUNTIME / "label_vault.json"
    commitment = load(REPORT / "label_vault_commitment.json")
    if sha(vault_path) != commitment["label_vault_sha256"]:
        raise RuntimeError("label_vault_changed")
    vault = load(vault_path)["records"]
    labels = {(r["session_id"], r["scored_window_index"]): r for r in vault}
    linked = [(row, labels[(row["session_id"], row["causal_order"] - 1)]) for row in predictions]
    truth = np.asarray([label["true_class"] for _, label in linked]); predicted = np.asarray([row["top_class"] for row, _ in linked])
    if (len(labels) != len(vault) or len(predictions) != len(labels)
            or len({(p["session_id"], p["causal_order"]) for p in predictions}) != len(predictions)
            or set(truth) != set(CLASSES)):
        raise ValueError("incomplete_or_duplicate_holdout")
    window = class_metrics(truth, predicted)
    write("candidate_window_metrics.json", {"schema_version": "v03155_window_metrics_v1", **window})
    write("candidate_per_class_metrics.json", {"schema_version": "v03155_per_class_v1", "classes": window["per_class"]})

    schedule = load(REPORT / "episode_schedule_manifest.json")["episodes"]
    pred_by_key = {(p["session_id"], p["causal_order"] - 1): p for p in predictions}
    episode_rows = []
    for episode in schedule:
        selected = [pred_by_key[(episode["session_id"], i)] for i in range(episode["start_scored_window"], episode["start_scored_window"] + episode["length"])]
        alerts = [i + 1 for i, row in enumerate(selected) if row["alert_emitted"]]
        episode_rows.append({"episode_id": episode["episode_id"], "class": episode["class"], "kind": episode["kind"],
                             "session_id": episode["session_id"], "session_group": episode["session_group"],
                             "variant_id": episode["variant_id"], "length": episode["length"],
                             "detected": bool(alerts), "first_alert_window": min(alerts) if alerts else None,
                             "alert_count": len(alerts)})
    attack_eps = [r for r in episode_rows if r["kind"] == "attack"]; benign_eps = [r for r in episode_rows if r["kind"] == "benign"]
    attack_alerts = sum(r["alert_count"] for r in attack_eps); benign_alerts = sum(r["alert_count"] for r in benign_eps)
    if not attack_eps or not benign_eps or len(attack_eps) + len(benign_eps) != len(schedule):
        raise ValueError("incomplete_episode_schedule")
    delays = [r["first_alert_window"] for r in attack_eps if r["detected"]]
    episode = {"schema_version": "v03155_episode_metrics_v1",
               "attack_episode_count": len(attack_eps), "benign_episode_count": len(benign_eps),
               "attack_episode_recall": float(np.mean([r["detected"] for r in attack_eps])),
               "episode_alert_precision": attack_alerts / (attack_alerts + benign_alerts) if attack_alerts + benign_alerts else None,
               "benign_episode_far": float(np.mean([r["detected"] for r in benign_eps])),
               "detection_by_first_window": float(np.mean([(r["first_alert_window"] or 999) <= 1 for r in attack_eps])),
               "detection_by_second_window": float(np.mean([(r["first_alert_window"] or 999) <= 2 for r in attack_eps])),
               "detection_by_third_window": float(np.mean([(r["first_alert_window"] or 999) <= 3 for r in attack_eps])),
               "detection_latency_mean": float(np.mean(delays)) if delays else None,
               "detection_latency_median": float(np.median(delays)) if delays else None,
               "detection_latency_max": max(delays, default=None),
               "unresolved_pending_rate": None, "episodes": episode_rows}
    write("candidate_episode_metrics.json", episode)
    states = Counter(p["primary_state"].split(":", 1)[0] for p in predictions)
    state = {"schema_version": "v03155_stateful_metrics_v1", "pending_windows": states["pre_alert_pending"],
             "review_windows": states["review_required"], "first_alerts": sum(p["alert_emitted"] for p in predictions),
             "continuations": states["post_alert_continuation"],
             "duplicate_suppression": sum(p["duplicate_alert_suppressed"] for p in predictions),
             # Снимок выхода не содержит журнала переходов и изоляции состояния.
             "first_alert_suppression": None, "eligible_but_not_emitted": None, "unresolved_pending": None,
             "cross_session_contamination": None, "cross_activity_contamination": None,
             "cross_candidate_contamination": None}
    write("candidate_stateful_metrics.json", state)

    def breakdown(field: str) -> dict:
        groups = defaultdict(list)
        for p, label in linked: groups[p[field] if field in p else label.get(field)].append((label["true_class"], p["top_class"]))
        return {str(k): class_metrics(np.asarray([x[0] for x in v]), np.asarray([x[1] for x in v])) for k, v in groups.items()}
    sessions = breakdown("session_id")
    write("candidate_per_session_metrics.json", {"schema_version": "v03155_per_session_v1", "sessions": sessions})
    write("candidate_per_group_metrics.json", {"schema_version": "v03155_per_group_v1", "groups": breakdown("session_group")})
    for filename, key in [("candidate_per_variant_metrics.json", "variant_id"), ("candidate_per_length_metrics.json", "length")]:
        values = defaultdict(list)
        for ep in episode_rows: values[str(ep[key])].append(ep)
        write(filename, {"schema_version": "v03155_breakdown_v1", "groups": {k: {"episode_count": len(v), "detected_rate": float(np.mean([x["detected"] for x in v]))} for k, v in values.items()}})

    probs = np.asarray([[p["probabilities"][c] for c in CLASSES] for p in predictions], float); truth_index = np.asarray([CLASSES.index(x) for x in truth])
    onehot = np.eye(len(CLASSES))[truth_index]
    calibration = {"schema_version": "v03155_calibration_v1", "brier": float(np.mean(np.sum((probs-onehot)**2, axis=1))),
                   "ece": ece(probs, truth_index), "log_loss": float(log_loss(truth_index, probs, labels=list(range(len(CLASSES))))),
                   "class_specific": {c: {"brier": float(np.mean((probs[:, i] - (truth_index == i))**2))} for i, c in enumerate(CLASSES)},
                   "calibration_fit_call_count": 0, "candidate_calibration_policy_passed": None}
    write("calibration_metrics.json", calibration)
    sets = [p["conformal_set"] for p in predictions]; sizes = np.asarray([len(s) for s in sets])
    coverage_by = {c: float(np.mean([c in s for s, t in zip(sets, truth) if t == c])) for c in CLASSES}
    conformal = {"schema_version": "v03155_conformal_v1", "overall_coverage": float(np.mean([t in s for t, s in zip(truth, sets)])),
                 "coverage_per_class": coverage_by, "average_set_size": float(np.mean(sizes)), "median_set_size": float(np.median(sizes)),
                 "singleton_rate": float(np.mean(sizes == 1)), "multi_class_rate": float(np.mean(sizes > 1)),
                 "empty_set_rate": float(np.mean(sizes == 0)), "wrong_only_rate": float(np.mean([bool(s) and t not in s for t, s in zip(truth, sets)])),
                 "conformal_fit_call_count": 0}
    conformal["candidate_conformal_policy_passed"] = conformal_passed(
        conformal["overall_coverage"], coverage_by, conformal["empty_set_rate"], conformal["wrong_only_rate"])
    write("conformal_metrics.json", conformal)

    matrices = {key: session["confusion_matrix"] for key, session in sessions.items()}
    coverage = defaultdict(lambda: [0, 0])
    for prediction, label in linked:
        counts = coverage[prediction["session_id"]]
        counts[0] += label["true_class"] in prediction["conformal_set"]
        counts[1] += not prediction["conformal_set"]
    write("bootstrap_intervals.json", bootstrap(matrices, episode_rows, coverage))
    write("drift_report.json", drift(rows(RUNTIME / "feature_rows.jsonl")))

    na = {"schema_version": "v03155_comparison_v1", "status": "not_applicable_baseline_ineligible",
          "baseline_comparator_eligible": False, "paired_comparison_completed": False,
          "paired_comparison_primary": False, "passed": None, "superiority_claimed": False,
          "limitation": "Historical PCAP feature path guesses generator profile from traffic shape."}
    write("baseline_metrics.json", na)
    for name in ["paired_window_comparison.json", "paired_episode_comparison.json", "per_class_paired_comparison.json", "auth_failures_paired_comparison.json", "comparative_noninferiority_report.json", "statistical_comparison_report.json"]:
        write(name, na)

    candidate_event = {"schema_version": "shadow_event_v1", "event_type": "decision_observation",
        "event_id": "1"*64, "idempotency_key": "2"*64, "event_created_at": "1970-01-01T00:00:00Z",
        "event_observed_at": "1970-01-01T00:00:00Z", "source_component": "filin_passive_exporter", "source_version": "v0.3.14",
        "candidate_id": "v03154:65a3dd912d845bc1", "candidate_manifest_sha256": sha(ROOT / "ml/artifacts/v0_3_15_4/candidate_manifest.json"),
        "source_bundle_sha256": sha(REPORT / "protocol_lock.json"), "source_prediction_sha256": predictions[0]["prediction_sha256"],
        "source_row_id": predictions[0]["immutable_row_id"], "source_run_id_hash": "3"*64,
        "activity_key_hash": predictions[0]["activity_key_hash"], "causal_order": 1, "event_sequence": 0,
        "primary_state": predictions[0]["primary_state"], "event_hash": "0"*64, "previous_event_hash": None,
        "action_authority": "none", "enforcement_allowed": False, "top_class": predictions[0]["top_class"],
        "top_probability": max(predictions[0]["probabilities"].values()), "benign_probability": predictions[0]["probabilities"]["benign"],
        "margin": 1.0, "conformal_set": predictions[0]["conformal_set"], "candidate_evidence": True,
        "strong_evidence": True, "weak_evidence": False}
    schema_error = None
    try: validate_event(candidate_event, verify_hash=False)
    except ValueError as exc: schema_error = str(exc)
    runtime_passed = None
    write("runtime_configuration_report.json", {
        "scope": "schema_only", "candidate_event_validation_passed": schema_error is None,
        "candidate_event_schema_error": schema_error, "tested_candidate_id": candidate_event["candidate_id"],
        "frozen_event_contract_sha256": sha(ROOT / "collectors/shadow/contracts/shadow_event_v1.schema.json"),
        "integrated_runtime_passed": runtime_passed})
    write("fault_execution_results.json", {"status": "BLOCKED" if schema_error else "NOT_EXECUTED",
                                           "reason": schema_error, "injection_count": 0})
    write("exact_latency_report.json", {"status": "NOT_ESTIMABLE", "complete_trace_count": 0,
                                         "capture_to_sink_p95_ms": None, "capture_to_sink_p99_ms": None,
                                         "exact_latency_policy_passed": False})
    write("resource_report.json", {"status": "NOT_ESTIMABLE", "resource_policy_passed": False})

    ack_records = []
    for status in ["accepted", "duplicate", "rejected_temporary", "rate_limited", "malformed", "unknown"]:
        wire = json.dumps({"status": status, "event_ref": digest(status)}).encode()
        ack_records.append(capture_synthetic_ack(wire=wire, status=status, event_id=digest(["ack", status]), runtime_directory=RUNTIME / "raw_ack", synthetic_sink=True))
    write("raw_ack_evidence_report.json", {"schema_version": "v03155_raw_ack_v1", "statuses": [r["status"] for r in ack_records],
          "record_count": len(ack_records), "scope": "synthetic_ack_fixture",
          "privacy_scan_passed": all(r["privacy_scan_passed"] for r in ack_records)})

    gates = {"benign_recall": window["benign_recall"] >= .98, "fpr": window["fpr"] <= .02,
             "attack_macro_recall": window["attack_macro_recall"] >= .95, "attack_macro_f1": window["attack_macro_f1"] >= .95,
             "each_attack_recall": min(window["per_class"][c]["recall"] for c in ATTACKS) >= .90,
             "attack_episode_recall": episode["attack_episode_recall"] >= .95,
             "episode_alert_precision": episode["episode_alert_precision"] is not None and episode["episode_alert_precision"] >= .95,
             "benign_episode_far": episode["benign_episode_far"] <= .05,
             "detection_by_second_window": episode["detection_by_second_window"] >= .95,
             "stateful": all(state[k] == 0 for k in ["first_alert_suppression", "eligible_but_not_emitted", "unresolved_pending", "cross_session_contamination", "cross_activity_contamination", "cross_candidate_contamination"])}
    scientific = (all(gates.values()) and conformal["candidate_conformal_policy_passed"]
                  and calibration["candidate_calibration_policy_passed"] is True)
    promotion = {"schema_version": "v03155_promotion_v1", "scientific_absolute_gates_passed": scientific,
        "baseline_comparator_eligible": False, "paired_comparison_required": False, "integrated_runtime_passed": runtime_passed,
        "promotion_decision": "not_promoted", "candidate_v03154_promoted": False,
        "candidate_ready_for_v0_3_16_staging_connector_readiness": False,
        "blocking_defects": [schema_error] if schema_error else ["runtime_not_measured"],
        "superiority_claimed": False}
    write("promotion_decision.json", promotion)
    write("scientific_gate_report.json", {"schema_version": "v03155_scientific_gates_v1", "gates": gates,
          "candidate_window_policy_passed": all(list(gates.values())[:4]), "candidate_per_class_policy_passed": gates["each_attack_recall"],
          "candidate_episode_policy_passed": all(gates[k] for k in ["attack_episode_recall", "episode_alert_precision", "benign_episode_far", "detection_by_second_window"]),
          "candidate_stateful_policy_passed": gates["stateful"], "all_absolute_scientific_gates_passed": scientific})
    print(json.dumps({"scientific_passed": scientific, "runtime_passed": runtime_passed, "promoted": False,
                      "schema_error": schema_error}, ensure_ascii=False))
    return 0 if promotion["candidate_v03154_promoted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
