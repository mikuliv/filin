from pathlib import Path
import subprocess
import sys

import pandas as pd
import pytest

from tools.lab_console import v0473_stage as stage


def test_stage_import_before_console_initialization():
    # Другие тесты могли уже загрузить консоль и скрыть цикл импортов.
    subprocess.run(
        [sys.executable, "-B", "-c",
         "from tools.lab_console.v0473_stage import source_criterion_results\n"
         "from lab_console import create_app"],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
    )


def test_active_digest_before_deserialization(tmp_path, monkeypatch):
    monkeypatch.setattr(stage, "ROOT", tmp_path)
    artifact = tmp_path / "runtime/v0_3_15_4/v03154_candidate.joblib"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"damaged")
    with pytest.raises(ValueError, match="artifact_integrity"):
        stage.predict_active(pd.DataFrame([[0.] * 51], columns=stage.feature_order()))

def test_session_and_note_survive_reopening(tmp_path):
    import re
    from fastapi.testclient import TestClient
    from lab_console.app import create_app
    from lab_console.config import Settings

    def open_session():
        client = TestClient(create_app(Settings(token="test-token", runtime_dir=tmp_path), tmp_path / "state.db"))
        client.post("/login", data={"token": "test-token"}, follow_redirects=False)
        page = client.get("/ui/v0473-validations/summary")
        client.headers["x-csrf-token"] = re.search('data-csrf="([^"]+)"', page.text)[1]
        return client

    client = open_session()
    api = "/api/console/v1"
    cards = client.get(api + "/incident-cards").json()
    assert cards
    for card in cards:
        assert client.get(api + "/incident-cards/" + card["card_token"]).status_code == 200
    base = api + "/v0473-validations"
    request = {"protocol_revision": "v0_4_7_3_protocol_r1", "role": "control_data_custodian"}
    created = client.post(base, json=request).json()
    token = created["validation_token"]
    url = base + "/" + token
    op = dict(capability_token=created["capability_token"], role="validation_reviewer",
              expected_revision=0, note="Первичная проверка")
    review = api + "/v0473-reviews/" + token
    assert client.post(review + "/notes", json={**op, "role": "inference_operator"}).status_code == 400
    assert client.post(review + "/notes", json=op).json()["saved"]
    assert client.post(review + "/notes", json=op).status_code == 400
    client.post(base, json=request)
    reopened = open_session()
    assert reopened.get(url).json()["revision"] == 1
    assert "capability_token" not in reopened.get(url).json()
    assert reopened.get(review).json()["notes"] == [op["note"]]
    assert reopened.post(review + "/complete", json=op).status_code == 501


def test_unverified_proposal_has_no_admission(tmp_path):
    from lab_console.database import Database
    from lab_console.candidate_proposals import CandidateProposalService

    db = Database(tmp_path / "state.db")
    db.migrate()
    proposals = CandidateProposalService(db, tmp_path)
    token = proposals.list()[0]["proposal_token"]
    assert proposals.leakage_assessment()["status"] != "passed"
    assert not proposals.compatibility(token)["direct_pairwise_comparison_allowed"]
    gate = proposals.gate(token, manual_review_completed=True)
    assert not gate["all_mandatory_passed"]
    assert gate["not_assessable_count"] > 0

def test_prediction_change_after_freeze(tmp_path):
    from lab_console.database import Database
    from lab_console.blind_validations import BlindValidationService

    db = Database(tmp_path / "blind.db")
    db.migrate()
    service = BlindValidationService(db, tmp_path, import_official=False)
    state = service.create()
    token = state["validation_token"]
    work = service._work(token)
    inputs = service._read(work / "inference/input-package.json")
    rows = [{"window_id": x["window_id"], "predicted_class": "benign", "valid": True,
             "confidence": 0.6, "abstained": False} for x in inputs["rows"] if x["scored"]]
    for participant in ("active_candidate", "proposal"):
        package = {"participant_kind": participant, "execution_identity": participant,
                   "control_pack_commitment": state["label_commitment"]["label_package_sha256"],
                   "input_package_sha256": inputs["package_sha256"], "prediction_rows": rows}
        state["inference_runs"].append({"participant_kind": participant, "status": "completed",
                                        "execution_id": participant, "prediction_package": package})
    service._save(state)
    service.freeze_predictions(token)
    labels = service._read(work / "custodian/label-package.json")
    service._verified_predictions(service.get(token), labels)
    path = work / "inference/proposal-predictions.json"
    changed = service._read(path)
    changed["prediction_rows"].pop()
    service._write(path, changed)
    with pytest.raises(ValueError, match="prediction_commitment"):
        service._verified_predictions(service.get(token), labels)

def test_task_boundaries(tmp_path):
    import signal
    from unittest.mock import Mock, patch
    from lab_console.jobs import supervised

    process = Mock(pid=237)
    process.poll.return_value = None
    with patch.object(supervised.os, "getpgid", return_value=91, create=True), \
         patch.object(supervised.os, "killpg", create=True) as send:
        with pytest.raises(RuntimeError, match="foreign"):
            supervised.terminate_group(process)
        send.assert_not_called()
    with patch.object(supervised.os, "getpgid", return_value=237, create=True), \
         patch.object(supervised.os, "killpg", create=True) as send:
        supervised.terminate_group(process)
        send.assert_called_once_with(237, signal.SIGTERM)
        process.wait.assert_called_once()


def test_exclusive_group_and_log_limit(tmp_path):
    import sys
    import time
    from lab_console.database import Database
    from lab_console.jobs.supervised import ConsoleRunner
    from ml.tests.test_v043_lab_console import _temporary_catalog

    catalog = _temporary_catalog(tmp_path, 15)
    task = catalog.get("sleeper")
    task.update(argv=[sys.executable, "-c", "import time;print('a'*1000,flush=True);time.sleep(.6)"],
                log_limit_bytes=128)
    catalog.tasks["second"] = dict(task, task_id="second")
    db = Database(tmp_path / "test.db")
    db.migrate()
    runner = ConsoleRunner(catalog, db, tmp_path)
    run = runner.run("sleeper")
    with pytest.raises(ValueError, match="parallel_limit"):
        runner.run("second")
    deadline = time.monotonic() + 10
    while runner.get(run["id"])["status"] == "running" and time.monotonic() < deadline:
        time.sleep(.02)
    assert runner.get(run["id"])["status"] == "succeeded"
    assert (tmp_path / "logs" / (run["id"] + ".log")).stat().st_size == 128


def test_previous_admission_is_archived_even_after_restart(tmp_path):
    from fastapi.testclient import TestClient
    from lab_console.app import create_app
    from lab_console.config import Settings

    base = "/api/console/v1/candidate-proposals"
    for _ in range(2):
        app = create_app(Settings(token="test-token", runtime_dir=tmp_path), tmp_path / "api.db")
        with TestClient(app) as client:
            client.post("/login", data={"token": "test-token"}, follow_redirects=False)
            proposal = client.get(base).json()[0]
            current = base + "/" + proposal["proposal_token"]
            assert proposal["admission_status"] == proposal["proposal_status"] == "review_pending"
            assert proposal["historical_admission"]["gate_result"]["all_mandatory_passed"] is True
            assert client.get(current).json()["admission_status"] == "review_pending"
            gate = client.get(current + "/gate").json()
            assert gate == proposal["gate_result"]
            assert not gate["all_mandatory_passed"] and gate["not_assessable_count"]
            review = client.get(current + "/review").json()
            assert client.get("/ui/candidate-proposals/" + proposal["proposal_token"]).status_code == 200
            assert client.get("/ui/candidate-proposal-reviews/" + review["review_id"]).status_code == 200
            assert review["decision"] is None
            assert review["historical_decision"]["decision"] == "admitted_to_separate_validation"


def test_blind_gate_requires_independent_evidence_even_with_perfect_metrics(tmp_path):
    from lab_console.database import Database
    from lab_console.blind_validations import BlindValidationService

    db = Database(tmp_path / "blind.db")
    db.migrate()
    service = BlindValidationService(db, tmp_path, import_official=False)
    metrics = dict(benign_recall=1, false_positive_rate=0, attack_macro_recall=1,
                   attack_macro_f1=1, worst_attack_recall=1, missing_prediction_count=0,
                   duplicate_prediction_count=0, invalid_prediction_count=0)
    state = dict(validation_token="blind-example", validation_lineage_id="legacy", status="completed",
                 evaluation={"participants": {"active_candidate": metrics, "proposal": metrics}},
                 acceptance_definition=service.acceptance_definition(), post_unlock_official_inference_count=1,
                 overlap_assessment={"status": "passed"}, blindness_gate={"status": "passed"},
                 label_status={"unlocked": False}, label_unlock_authorization={"authorized": True},
                 acceptance_result={"all_mandatory_passed": True},
                 final_decision={"decision": "passed_for_registration_review"})
    service._save(state)
    with pytest.raises(ValueError, match="unverified_preconditions"):
        service.unlock_labels("blind-example")
    for loaded in (service.list()[0], service.get("blind-example")):
        assert loaded["overlap_assessment"]["status"] == loaded["blindness_gate"]["status"] == "not_assessable"
        gate = loaded["acceptance_result"]
        assert gate == service._acceptance(loaded)
        assert not gate["all_mandatory_passed"] and gate["not_assessable_count"] > 0
        results = {r["name"]: r["status"] for r in gate["results"]}
        assert results["overlap_gate_passed"] == results["comparability"] == "not_assessable"
        assert results["no_post_unlock_inference"] == "failed"
        assert results["active_attack_macro_f1"] == "passed"
        assert loaded["final_decision"] is None
        assert loaded["historical_decision"]["decision"] == "passed_for_registration_review"


def test_missing_representative_source_is_not_verified(monkeypatch):
    from fastapi import HTTPException
    from lab_console import app, cards

    real = cards.representative_sources

    def incomplete():
        sources = real()
        sources["hypotheses"] = {"status": "unavailable", "source": "missing"}
        return sources

    monkeypatch.setattr(cards, "representative_sources", incomplete)
    with pytest.raises(HTTPException) as error:
        app._card_part(None, "representative", "card")
    assert error.value.status_code == 409
    assert error.value.detail == "unverified_card_source"


def test_recover_interrupted_cancellation(tmp_path):
    from lab_console.database import Database, now
    from lab_console.jobs.supervised import ConsoleRunner

    db = Database(tmp_path / "test.db")
    db.migrate()
    with db.connect() as con:
        con.execute("INSERT INTO task_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            "old", "sleeper", "cancelling", 1, None, "sha", "commit", "clean", now(), None, "missing", None))
    assert ConsoleRunner(None, db, tmp_path).get("old")["status"] == "orphaned"
