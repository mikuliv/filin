"""Проверки доставки, происхождения и сохранности ручных решений."""
import json
from pathlib import Path

import pytest

from collectors.shadow.integrated_exporter import IntegratedPassiveExporter
from collectors.shadow.integrated_sink import LocalIdempotentSink
from collectors.shadow.tests.behavioral_helpers import events
from lab_console.candidate_proposals import CandidateProposalService, REVIEW_STEPS
from lab_console.cases import CaseRegistry
from lab_console.database import Database
from lab_console.review import ReviewService
from ml.tests import test_vnext_correlation_integrity as sample
from ml.tests.test_incident_intelligence_c45 import result
from tools.incident_intelligence.analytical import validate


@pytest.mark.parametrize("capacity", [1, 3])
def test_repeat_before_ack_survives_restart(tmp_path, capacity):
    sink = LocalIdempotentSink()
    before = IntegratedPassiveExporter(sink, tmp_path, capacity=capacity)
    event = events(1)[0]
    assert before.submit(event).accepted
    assert not before.submit(event).accepted
    after = IntegratedPassiveExporter(sink, tmp_path)
    assert after.recover() == 1
    assert after.drain() and len(sink.events) == 1
    assert after.checkpoint.acknowledged == {event["idempotency_key"]}


def test_narrow_deny_prevents_general_downgrade():
    data = sample._pipeline(*(sample._sample(t, (80, 81, 82, 83, 84)) for t in (sample.START, sample.END)))
    subject = sample._subject(data)
    service = next(e["target"] for e in data["graph"]["edges"] if e["edge_type"] == "ACCESSED_SERVICE")
    deny = sample._fact(subject, value=False, provenance={"record_ref": "asset/1", "service_ids": [service]})
    profile = sample.build_context_profile([sample._fact(subject), deny], sample.START)
    assert sample._scores(sample.correlate(**data, context=profile)) == sample._scores(
        sample.correlate(**data, context=None)
    )


def test_reverse_observation_is_not_valid_provenance():
    data = sample._pipeline(sample._sample(sample.START), sample._sample(sample.END))
    graph = data["graph"]
    edge = next(e for e in graph["edges"] if e["edge_type"] == "OBSERVED_IN")
    graph["edges"].append(dict(edge, source=edge["target"], target=edge["source"]))
    data["graph"] = sample.with_digest(graph, id_field="graph_id", id_prefix="graph")
    with pytest.raises(ValueError, match="cycle"):
        sample.correlate(**data, context=None)


def test_case_read_checks_content(tmp_path):
    record = CaseRegistry().get("normal")
    record["console_view"]["card"]["card_id"] = "changed"
    folder = tmp_path / "normal"
    folder.mkdir()
    (folder / "laboratory_case_bundle.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="semantic_content_mismatch"):
        CaseRegistry(tmp_path).get("normal")


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "reviews.sqlite")
    db.migrate()
    return db


def test_resume_requires_same_case_and_source(database):
    service = ReviewService(database)
    first = service.create("card", "a" * 64, "case_a")
    for case, sha in [("case_b", "a"), ("case_a", "b")]:
        assert service.create("card", sha * 64, case)["review_session_id"] != first["review_session_id"]
    assert service.active_for_card("card") is None
    assert service.create("card", "a" * 64, "case_a")["review_session_id"] == first["review_session_id"]


def test_audit_cannot_overwrite_newer_note(database, monkeypatch):
    service = ReviewService(database)
    key = service.create("card", "a" * 64)["review_session_id"]
    original = database.audit

    def intervening_write(*args):
        monkeypatch.setattr(database, "audit", original)
        service.add_note(key, "Вторая запись")
        return original(*args)

    monkeypatch.setattr(database, "audit", intervening_write)
    service.add_note(key, "Первая запись")
    saved = service.get(key)
    assert saved["version"] == 3 and len(saved["notes"]) == 2
    assert len(saved["audit_event_ids"]) == 3


def test_catalog_preserves_local_review(database, tmp_path):
    service = CandidateProposalService(database, tmp_path)
    token = service.list()[0]["proposal_token"]
    key = service.create_review(token)["review_id"]
    service.update_review(key, completed_steps=REVIEW_STEPS)
    service.complete_review(key, "rejected", "Проверка", [], "close_proposal")
    saved = CandidateProposalService(database, tmp_path).get(token)
    assert saved["admission_status"] == "rejected" and saved["review_id"] == key


def test_comparison_uses_current_compatibility(database, tmp_path):
    service = CandidateProposalService(database, tmp_path)
    proposal = service.list()[0]
    assert proposal["comparison"]["compatibility"] == service.compatibility(proposal["proposal_token"])


def test_invalid_window_does_not_change_history(tmp_path):
    from lab.network_validation.feature_adapter import SessionFeatureAdapter

    adapter = SessionFeatureAdapter()
    path = tmp_path / "conn.log"
    line = '{"ts":0,"proto":"tcp"}\n'
    path.write_text(line + '{"ts":1e999,"proto":"tcp"}\n')
    with pytest.raises(ValueError):
        adapter.extract_window(tmp_path, "s", 0, window_duration_seconds=2)
    path.write_text(line)
    fresh = SessionFeatureAdapter()
    assert adapter.extract_window(tmp_path, "s", 0, window_duration_seconds=2) == fresh.extract_window(
        tmp_path, "s", 0, window_duration_seconds=2
    )


@pytest.mark.parametrize("source", ["conn0", "conn.log.gz", "TCP ", "missing_conn", "network.flow"])
def test_full_coverage_cannot_hide_missing_inputs(source):
    with pytest.raises(ValueError, match="D2"):
        validate(result("POSITIVE", detector_id="D2", coverage="FULL", missing=[source]))


def test_tied_prototypes_have_no_single_leader(monkeypatch):
    from tools.vnext import detection

    obs, events = sample._sample(sample.START, (80,) * 4, http=200)
    features = sample.build_feature_bundle(obs, events)
    prototype = detection.PrototypeDistanceDetector
    for order in (prototype.PROTOTYPES, dict(reversed(prototype.PROTOTYPES.items()))):
        monkeypatch.setattr(prototype, "PROTOTYPES", order)
        outputs = detection.detect(features)[0]["detector_outputs"]
        assert next(row for row in outputs if row["detector_id"] == prototype.detector_id)["decision"] == "insufficient_evidence"


def test_archive_keeps_score_without_transferring_partial_d2():
    from tools.incident_intelligence import b17

    obs, events = sample._sample(sample.START)
    key = obs["bundle_id"]
    lock = json.loads((Path("docs/research/b812-lock.json")).read_bytes())
    predictions = {k: [0., 0] for k in sorted(b17.METHODS)}
    predictions["D2"] = [0.9, 1]
    rows = b17.adapt(dict(obs=obs, group="local", events=events, native=[0., 0, []],
                          v=dict.fromkeys(lock["features"], 0.)),
                     dict(id=key, group="local", pred=predictions), dict(id=key, x={}), lock)
    assert b17.summarize(rows)["methods"]["ABSTAIN"] == ["D2"]
    assert next(r for r in rows if r["detector_id"] == "D2")["score"] == 0.9


def test_representative_card_reads_one_snapshot(monkeypatch):
    from lab_console import app, cards

    snapshots = iter([cards.representative_sources()])
    monkeypatch.setattr(cards, "representative_sources", lambda: next(snapshots))
    assert app._card_part(None, "representative", "graph")


def test_unknown_backend_tree_is_not_approved(monkeypatch):
    from lab_console import adapters, current_sources

    monkeypatch.setattr(adapters, "git_value", lambda *args: "unknown" if args[0] == "rev-parse" else "")
    assert not current_sources.project_status()["backend_isolated"]
