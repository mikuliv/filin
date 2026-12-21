"""Проверка происхождения записей без вызова модели, Docker и сетевых кампаний."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from collectors.shadow.acknowledgement import make_ack
from collectors.shadow.candidate_registry import validate_v2
from collectors.shadow.event_model_v2 import generate_event
from lab.sensor import run_zeek
from lab.vnext import labctl
from lab_console.blind_validations import BlindValidationService, REVIEW_STEPS
from lab_console.candidate_proposals import CandidateProposalService
from lab_console.corrective_cycles import corrective_proposal, failure_analysis
from lab_console.database import Database
from lab_console.lab_runs import LaboratoryRunService
from lab_console.v0473_validations import validation_view
from ml.experiments.v0_3_15_4.run_campaign import scenario_error
from ml.experiments.v0_3_15_5_1 import run_campaign as trial
from tools.vnext.context import network_context_feature_values
from tools.vnext.features import network_context_group


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "test.sqlite")
    db.migrate()
    return db


def test_http_scenario_minimum_and_unique_paths():
    post = [dict(uid=str(i), method="POST", uri="/auth/login", status_code=401) for i in range(2)]
    get = [dict(uid=str(i), method="GET", uri=f"/{i}", status_code=404) for i in range(4)]
    for name, requests in (("auth_failures", post), ("web_probe", get)):
        assert scenario_error(name, requests) is None
        assert scenario_error(name, requests[:-1]) == "insufficient_requests"
    get[3]["uri"] = "/1?query"
    assert scenario_error("web_probe", get) == "insufficient_requests"


def test_resume_cannot_use_an_old_boolean_receipt(tmp_path):
    fields = ("training-campaign", "validation-campaign", "protocol", "data-policy", "selection-policy",
              "validation-policy", "output-root", "report-dir", "artifact-dir")
    complete = ("worktree_audit protocol_freeze feature_schema condition_independence training_preflight "
                "training_campaign training_integrity training_audits grouped_oof decision_selection "
                "validation_preflight validation_campaign validation_integrity validation_lock internal_validation")
    state = tmp_path / "stage_state.json"
    initial = json.dumps(dict.fromkeys(complete.split(), True))
    state.write_text(initial, encoding="utf-8")
    runner = Path(__file__).parents[1] / "experiments/v0_3_9/run_v0_3_9_stage.py"
    args = [arg for key in fields for arg in ("--" + key, str(tmp_path))]
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", str(runner), "--resume", *args],
                            cwd=tmp_path, capture_output=True, timeout=30)
    assert result.returncode != 0 and b"transition_evidence_required" in result.stderr
    assert state.read_text(encoding="utf-8") == initial


def test_old_logs_cannot_validate_a_new_attempt(tmp_path, monkeypatch):
    prior = tmp_path / "conn.log"
    prior.write_text("old")
    monkeypatch.setattr(run_zeek, "subprocess", None)
    monkeypatch.setattr(sys, "argv", ["zeek", "--strict", "--pcap", "unused", "--output-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        run_zeek.main()
    assert exc.value.code != 0 and prior.read_text() == "old"


def test_service_and_connection_outcome(tmp_path, monkeypatch):
    monkeypatch.setattr(labctl, "ARTIFACT_ROOT", tmp_path)
    root = tmp_path / "sample"
    (root / "capture").mkdir(parents=True)
    (root / "capture/traffic.pcap").write_bytes(b"fixture")
    (root / "zeek").mkdir()
    target = dict(instance_id="one", target_id="test", network_scope="docker_internal")
    (root / "generator-result.json").write_text(json.dumps({"target_capabilities": target}))
    row = {"ts": 1700000000, "id.orig_h": "192.0.2.1", "id.resp_h": "192.0.2.2",
           "id.orig_p": 50000, "id.resp_p": 80}
    inputs = [dict(row, proto=p) for p in ("tcp", "udp")]
    inputs.append(dict(row, proto="tcp", conn_state="SF"))
    (root / "zeek/conn.log").write_text("".join(json.dumps(r) + "\n" for r in inputs))
    events, obs, _ = labctl.normalize(root, row["id.orig_h"], row["id.resp_h"], False)
    assert [r["action"]["outcome"] for r in events] == ["unknown", "unknown", "success"]
    ids = {x["entity_id"] for r in events for x in r["entity_refs"] if x["role"] == "target"}
    assert len(ids) == 2
    values = network_context_feature_values(events)
    assert values["connection_success_ratio"] == 1
    assert values["failed_connection_ratio"] == 0
    missing = network_context_group(obs, events[:2])
    assert "connection_success_ratio" not in missing["values"]
    assert {m["feature_name"] for m in missing["missing_data"]} == {"connection_success_ratio", "failed_connection_ratio"}


def test_archived_scores_and_decisions_are_separate():
    data = validation_view("summary")
    assert data["technical_status"] == "failed_validation"
    assert data["archive"]["acceptance_criterion_count"] == 48
    assert data["data"]["counts"] == {"passed": 10, "NOT_ASSESSABLE": 31, "failed": 7}
    assert data["data"]["verified_executions"] == 0
    assert data["data"]["manual_review"] == "NOT_ASSESSABLE"
    for payload in (corrective_proposal("decision"), failure_analysis("readiness")):
        assert payload["data"]["historical_record"]
        assert not payload["data"]["historical_permissions_valid"]
    for view, key in (("class-metrics", "per_class"), ("episodes", "episode_precision"),
                      ("detection-delay", "first_detection_latency_seconds_mean"),
                      ("abstentions", "abstention_count")):
        metrics = validation_view(view)["data"]
        assert set(metrics) == {"active_candidate", "proposal"}
        assert all(key in participant for participant in metrics.values())


def test_review_requires_explicit_progress_and_preserves_final_decision(database, tmp_path):
    service = BlindValidationService(database, tmp_path, import_official=False)
    service._save(dict(validation_token="blind-example", validation_lineage_id="old", status="compared",
                       control_pack={"control_pack_id": "old"}, acceptance_result={"results": []}, limitations=[]))
    review_id = service.create_review("blind-example")["review_id"]
    with pytest.raises(ValueError, match="incomplete_review"):
        service.complete_review(review_id, "failed_validation", "Итог")
    assert not service.review(review_id)["completed_steps"]
    service.update_review(review_id, completed_steps=REVIEW_STEPS)
    decision = service.complete_review(review_id, "failed_validation", "Итог")["decision"]
    assert decision["unresolved_critical_differences"] is None
    with pytest.raises(ValueError, match="review_closed"):
        service.complete_review(review_id, "withdrawn", "Изменение")
    with pytest.raises(ValueError, match="review_closed"):
        service.update_review(review_id, note="Поздняя заметка")
    assert service.get("blind-example")["final_decision"] == decision


def test_dry_run_checks_plan_digest(database, tmp_path):
    service = LaboratoryRunService(database, tmp_path)
    run = service.create("full-replay-r1", "current", "normal", "full_laboratory_replay", "local-offline-cpu")
    token = run["run_token"]
    assert service.dry_run(token)["scope"] == "stored_card_only"
    changed = dict(run["plan"], plan_sha256="0" * 64)
    with database.connect() as con:
        con.execute("UPDATE laboratory_runs SET plan_json=? WHERE token=?", (json.dumps(changed), token))
    for action in (service.validate, service.dry_run):
        with pytest.raises(ValueError, match="plan_sha_mismatch"):
            action(token)


def test_late_result_cannot_overwrite_cancellation(database, tmp_path, monkeypatch):
    service = CandidateProposalService(database, tmp_path, import_official=False)
    monkeypatch.setattr(service, "get", lambda token: {})
    record = dict(training_execution_id="texec_test", proposal_token="test", training_semantic_id="one", status="running")
    service._save_training(record)
    assert service.cancel_training("test")["status"] == "cancel_requested"
    record.update(status="completed", model_artifact_sha256="a" * 64)
    service._save_training(record)
    assert service.training_runs("test")[0]["status"] == "cancelled"
    assert "model_artifact_sha256" not in record
    with pytest.raises(ValueError, match="training_already_final"):
        service._save_training(dict(record, status="completed"))


def test_reject_wrong_feature_hash_before_model_loading(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, "RUNTIME", tmp_path)
    monkeypatch.setattr(trial, "verify_lock", lambda: None)
    monkeypatch.setattr(trial, "load_verified", lambda *a: pytest.fail("unexpected model access"))
    features = tmp_path / "feature_rows.jsonl"
    trial.write_jsonl(features, [dict(feature_row_id=str(i), feature_row_sha256="0" * 64, features={}) for i in range(2280)])
    report = tmp_path / "feature_provenance_report.json"
    trial.write_json(report, {"feature_rows_sha256": trial.sha(features)})
    with pytest.raises(ValueError, match="feature_vector_hash_mismatch"):
        trial.prediction_phase()
    features.write_bytes(b"")
    with pytest.raises(ValueError, match="file_hash_mismatch"):
        trial.prediction_phase()


def test_link_checks_capture_and_feature_fields():
    pred = dict(prediction_id="pred_" + "1" * 64, prediction_sha256="2" * 64,
                source_capture_id="cap_" + "3" * 64, source_capture_sha256="4" * 64,
                feature_row_id="row_" + "5" * 64, feature_row_sha256="6" * 64,
                candidate_id="v03154:65a3dd912d845bc1", session_id="runtime_contract_baseline_001",
                causal_order=1, activity_key="7" * 64)
    event = generate_event(event_type="decision_observation", session_id=pred["session_id"], source_sequence=1,
                           activity_key=pred["activity_key"], prediction=pred,
                           payload={"state": "observed", "alert_class": None, "reason_code": "fixture"})
    index = {pred["prediction_id"]: pred}
    assert validate_v2(event, prediction_index=index)
    for field in ("feature_row_sha256", "source_capture_sha256"):
        altered = dict(event, prediction_ref={**event["prediction_ref"], field: "8" * 64})
        with pytest.raises(ValueError, match="prediction_linkage_mismatch"):
            validate_v2(altered, prediction_index=index)


def test_campaign_rejects_summaries_without_streams(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, "RUNTIME", tmp_path)
    monkeypatch.setattr(trial, "verify_lock", lambda: None)
    for phase in ("capture", "zeek", "feature", "prediction", "event", "runtime"):
        monkeypatch.setattr(trial, phase + "_phase", lambda: pytest.fail("unexpected phase"))
    for name, key, n in (("capture_integrity_report", "capture_count", 2400),
                         ("zeek_processing_report", "processed_capture_count", 2400),
                         ("feature_provenance_report", "row_count", 2280),
                         ("prediction_integrity_report", "prediction_count", 2280),
                         ("event_manifest", "source_event_count", 2280),
                         ("integrated_runtime_report", "sink_unique_event_count", 2280)):
        trial.write_json(tmp_path / (name + ".json"),
                         {key: n, "scope": "local_batch_submit_and_drain", "integrated_runtime_passed": True})
    with pytest.raises(RuntimeError, match="incomplete_campaign"):
        trial.main()
    assert not (tmp_path / "campaign_completion.json").exists()


def test_delivery_requires_consistent_ack_and_measured_times(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, "RUNTIME", tmp_path)
    events = [dict(event_id=str(i), idempotency_key=str(i)) for i in range(2)]
    samples = [dict(worker=i, offset=0, event_ids=[str(i)], accepted=1, submit_ns=2,
                    drain_ns=3, submit_and_drain_ns=5) for i in range(2)]
    batch, ack = tmp_path / "batch_samples.jsonl", tmp_path / "raw_ack/raw_ack.jsonl"
    trial.write_jsonl(batch, samples)
    trial.write_jsonl(ack, [make_ack(e) for e in events])
    runtime = dict(batch_count=2, raw_ack_count=2, raw_ack_sha256=trial.sha(ack),
                   batch_samples_sha256=trial.sha(batch), batch_percentiles_ms={"p50": 0.000005})
    assert trial.verify_delivery(runtime, events) == runtime["batch_percentiles_ms"]
    with pytest.raises(ValueError, match="batch_percentile_mismatch"):
        trial.verify_delivery(dict(runtime, batch_percentiles_ms={"p50": 1}), events)
    trial.write_jsonl(ack, [make_ack(events[0])] * 2)
    with pytest.raises(ValueError, match="ack_event_mismatch"):
        trial.verify_delivery(dict(runtime, raw_ack_sha256=trial.sha(ack)), events)


@pytest.mark.parametrize("incoming", ["blind-example", "blind-next"])
def test_official_import_keeps_review_link(database, tmp_path, incoming):
    service = BlindValidationService(database, tmp_path, import_official=False)
    initial = dict(validation_token="blind-example", validation_lineage_id="old", status="compared",
                   control_pack={"control_pack_id": "old"}, acceptance_result={"results": []}, limitations=[],
                   created_at="2026-01-01T00:00:00Z")
    service._save(initial)
    official = dict(initial, validation_token=incoming)
    service._write(service.root / "official-evidence.json", {"state": official})
    key = service.create_review("blind-example")["review_id"]
    service.update_review(key, note="Запись оператора")
    notes = service.review(key)["notes"]
    assert notes
    reopened = BlindValidationService(database, tmp_path)
    assert reopened.get("blind-example")["review_id"] == key
    assert reopened.review(key)["notes"] == notes


def test_volume_default_attempt_is_unique(tmp_path, monkeypatch):
    from unittest.mock import Mock

    attempts = []
    storage = Mock()
    storage.SensorArtifactStorage.return_value.run_zeek.side_effect = (
        lambda pcap, run, attempt: attempts.append(attempt) or Mock(returncode=1)
    )
    monkeypatch.setitem(sys.modules, "artifact_storage", storage)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "argv", ["zeek", "--pcap", "file", "--output-dir", str(tmp_path),
                                     "--storage-backend", "docker_volume"])
    for _ in range(2):
        with pytest.raises(SystemExit):
            run_zeek.main()
    assert len(set(attempts)) == 2
