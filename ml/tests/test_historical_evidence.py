"""Проверки, не требующие переобучения, раскрытия меток или запуска лаборатории."""

import json
from pathlib import Path

import numpy as np
import pytest

from ml.experiments.v0_3_15_5 import finalize_evaluation as evaluation


def test_distinct_session_estimands():
    # У всех сессий одинаковые доли, поэтому известны обе границы каждого интервала.
    matrix = np.eye(6, dtype=int)
    matrix[0, 1] = 1
    matrix[1, 0] = 1
    blocks = {str(i): matrix for i in range(20)}
    episodes = [
        {"session_id": name, "kind": kind, "first_alert_window": first, "alert_count": alerts}
        for name in blocks
        for kind, first, alerts in (("attack", 3, 2), ("attack", None, 0), ("benign", 1, 1))
    ]
    report = evaluation.bootstrap(blocks, episodes, {name: (1, 2) for name in blocks})
    for metric, expected in {
        "accuracy": 6 / 8, "fpr": 1 / 2, "auth_failures_recall": 1 / 2,
        "specificity": 1 / 2, "binary_recall": 5 / 6, "binary_precision": 5 / 6,
        "binary_f1": 5 / 6, "macro_f1": 5 / 6, "balanced_accuracy": 5 / 6,
        "attack_macro_recall": 0.9, "attack_macro_f1": 0.9,
        "attack_episode_recall": 0.5, "episode_alert_precision": 2 / 3,
        "benign_episode_far": 1, "detection_by_second_window": 0,
        "conformal_coverage": 1 / 8, "empty_set_rate": 2 / 8,
    }.items():
        assert report["intervals"][metric]["estimate"] == pytest.approx(expected)
        assert report["intervals"][metric]["ci95"] == pytest.approx([expected, expected])


def test_undefined_metrics_and_small_sample():
    matrix = np.zeros((6, 6), dtype=int)
    matrix[1, 1] = 1
    intervals = evaluation.bootstrap({"s": matrix}, [], {})["intervals"]
    assert intervals["accuracy"]["estimate"] == 1
    assert intervals["observed_attack_macro_recall"]["estimate"] == 1
    for metric in ("attack_macro_recall", "benign_episode_far", "fpr", "episode_alert_precision",
                   "conformal_coverage", "empty_set_rate"):
        assert intervals[metric]["estimate"] is None
    assert all(value["ci95"] is None for value in intervals.values())
    with pytest.raises(ValueError):
        evaluation.bootstrap({}, [], {})


def test_whole_session_blocks_and_partial_coverage():
    blocks = {"a": np.eye(6, dtype=int) * 10, "b": np.roll(np.eye(6, dtype=int), 1, axis=1)}
    intervals = evaluation.bootstrap(blocks, [], {"a": (60, 0)})["intervals"]
    assert intervals["accuracy"]["estimate"] == pytest.approx(10 / 11)
    assert intervals["accuracy"]["ci95"] == [0, 1]
    assert intervals["conformal_coverage"]["ci95"] is None
    with pytest.raises(ValueError):
        evaluation.bootstrap(blocks, [], {"a": (60, 1)})


def test_public_holdout_aggregates_without_reconstructing_missing_sets():
    directory = Path(__file__).resolve().parents[1] / "reports/v0_3_15_5"
    sessions = json.loads((directory / "candidate_per_session_metrics.json").read_text(encoding="utf-8"))["sessions"]
    episodes = json.loads((directory / "candidate_episode_metrics.json").read_text(encoding="utf-8"))["episodes"]
    assert all(s["class_order"] == evaluation.CLASSES for s in sessions.values())
    blocks = {name: row["confusion_matrix"] for name, row in sessions.items()}
    assert np.sum(list(blocks.values()), axis=0).tolist() == np.diag([3450, 70, 70, 70, 70, 70]).tolist()
    intervals = evaluation.bootstrap(blocks, episodes, {})["intervals"]
    assert intervals["fpr"]["ci95"] == [0, 0]
    assert intervals["attack_episode_recall"]["ci95"] == [1, 1]
    assert intervals["episode_alert_precision"]["ci95"] == [1, 1]
    assert intervals["conformal_coverage"]["ci95"] is None


def test_observed_denominators_and_class_coverage():
    scores = evaluation.class_metrics(np.array(["benign"]), np.array(["benign"]))
    assert scores["per_class"]["beacon"]["recall"] is None
    assert scores["attack_macro_f1"] is None
    assert scores["attack_macro_recall"] is None
    assert scores["fpr"] == 0
    assert evaluation.class_metrics(np.array(["beacon"]), np.array(["benign"]))["fpr"] is None
    with pytest.raises(ValueError):
        evaluation.class_metrics(np.array(["unknown"]), np.array(["benign"]))
    rates = {name: 1.0 for name in evaluation.ATTACKS}
    assert evaluation.conformal_passed(1.0, rates, 0, 0)
    assert not evaluation.conformal_passed(1.0, {**rates, "beacon": 0.89}, 0, 0)
    assert not evaluation.conformal_passed(1.0, {}, 0, 0)
    assert not evaluation.conformal_passed(0.94, rates, 0, 0)
    assert not evaluation.conformal_passed(1.0, rates, 0.06, 0)
    assert not evaluation.conformal_passed(1.0, rates, 0, 0.01)


def test_runtime_evidence_is_serialization_only(tmp_path, monkeypatch):
    from ml.experiments.v0_3_15_4 import audit_and_finalize as audit

    monkeypatch.setattr(audit, "REPORT", tmp_path)
    monkeypatch.setattr(audit, "RUNTIME", tmp_path)
    report = audit.runtime_evidence([{"top_class": "benign", "primary_state": "benign"}])
    latency = json.loads((tmp_path / "latency_report.json").read_text(encoding="utf-8"))
    assert latency["capture_to_sink_p99_ms"] is None
    assert not latency["passed"]
    assert report["event_count"] == 1
    assert report["serialization_elapsed_ns"] >= 0
    assert not report["all_gates_passed"]


def test_measure_submit_and_drain_not_capture_or_individual_latency(monkeypatch):
    from ml.experiments.v0_3_15_5_1 import run_campaign

    ticks = iter([100, 170, 400, 900, 920, 930])
    events = [{"event_id": "a"}, {"event_id": "b"}]
    calls = []

    class Exporter:
        def submit(self, event):
            from types import SimpleNamespace
            calls.append(event["event_id"])
            return SimpleNamespace(accepted=True)

        def drain(self):
            calls.append("drain")
            return True

    monkeypatch.setattr(run_campaign.time, "perf_counter_ns", lambda: next(ticks))
    sample = run_campaign.measure_batch(Exporter(), events)
    assert calls == ["a", "b", "drain"]
    assert sample == {"event_ids": ["a", "b"], "accepted": 2, "submit_ns": 70,
                      "drain_ns": 230, "submit_and_drain_ns": 300}

    monkeypatch.setattr(Exporter, "drain", lambda self: False)
    with pytest.raises(RuntimeError, match="^drain_failed$"):
        run_campaign.measure_batch(Exporter(), events)


def test_archived_claims_cannot_reopen_promotion():
    from ml.experiments.v0_3_15_5_1 import finalize_stage as stage

    def load(name):
        return json.loads((stage.REPORT / name).read_text(encoding="utf-8"))

    anchor = load("scientific_evidence_anchor.json")
    latency = load("exact_latency_report.json")
    resource = load("resource_report.json")
    issues = stage.promotion_limitations(anchor, latency, resource, True, True)
    assert set(issues) == {"synthetic_holdout", "interpolated_batch_timestamps", "process_tree_not_monitored"}
    assert stage.promotion_limitations(anchor, {**latency, "scope": "capture_to_sink"},
                                       {**resource, "scope": "runtime_process_tree"}, True, True) == issues
    missing = stage.promotion_limitations({}, {}, {}, False, False)
    assert {"candidate_identity", "integrated_runtime", "candidate_stateful_policy_passed",
            "unknown_latency_provenance", "unknown_resource_provenance"} <= set(missing)


def test_observed_http_evidence_requires_real_responses_and_distinct_requests():
    from ml.experiments.v0_3_15_4.run_campaign import scenario_error

    denied = [{"uid": str(i), "uri": "/auth/login", "method": "POST", "status_code": 401} for i in range(5)]
    probes = [{"uid": str(i), "uri": f"/test{i}", "method": "GET", "status_code": 404} for i in range(6)]
    assert scenario_error("auth_failures", denied) is None
    assert scenario_error("auth_failures", [{**denied[0], "status_code": 200}, *denied[1:]]) == "auth_outcome"
    assert scenario_error("auth_failures", [{**denied[0], "status_code": None}, *denied[1:]]) == "missing_response"
    assert scenario_error("auth_failures", []) == "missing_http"
    assert scenario_error("web_probe", probes) is None
    assert scenario_error("web_probe", probes[:1]) == "insufficient_requests"
    assert scenario_error("web_probe", probes[:1] * 6) == "duplicate_request"


def test_pooled_drift_is_not_a_class_or_session_analysis(monkeypatch):
    example = {"features": {"flow": 1}}
    monkeypatch.setattr(evaluation, "rows", lambda path: [example])
    report = evaluation.drift([example, {"features": {"flow": None}}])
    assert not report["class_specific_shift_completed"]
    assert not report["session_group_shift_completed"]
    assert report["feature_metrics"][0]["holdout_missing_rate"] == .5


def test_incomplete_stream_cannot_validate_itself(tmp_path, monkeypatch):
    from ml.experiments.v0_3_15_5_1 import run_campaign as stage

    monkeypatch.setattr(stage, "RUNTIME", tmp_path)
    for file in ("events", "predictions"):
        (tmp_path / (file + ".jsonl")).write_bytes(b"")
    with pytest.raises(ValueError, match="incomplete_stream"):
        stage.runtime_phase()


def test_prior_trial_locks_prevent_regeneration():
    from ml.experiments.v0_3_15_5 import predict_and_lock, snapshot_prelabel
    from ml.experiments.v0_3_15_5_1 import freeze_runtime

    for stage in (predict_and_lock, snapshot_prelabel, freeze_runtime):
        with pytest.raises(RuntimeError, match="historical_trial_already_locked"):
            stage.main()


def test_sink_restart_requires_a_new_sink(tmp_path, monkeypatch):
    from ml.experiments.v0_3_15_5_1 import run_runtime_audits as audit

    monkeypatch.setattr(audit, "FAULTS", ["sink_restart"])
    monkeypatch.setattr(audit, "REPORT", tmp_path)
    monkeypatch.setattr(audit, "RUNTIME", tmp_path)
    monkeypatch.setattr(audit, "rows", lambda path: [])
    report = audit.run_faults()
    assert not report["fault_subset_passed"]
    assert report["fault_unsupported_count"] == 1
    assert report["scenarios"][0]["injection_count"] == 0
