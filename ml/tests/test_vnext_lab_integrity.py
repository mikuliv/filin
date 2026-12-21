"""Локальные границы контекстных признаков и учёт очистки без запуска Docker."""
import json
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from lab.vnext import labctl as lab
from tools.vnext.detection import detect
from tools.vnext.features import build_feature_bundle
from tools.vnext.scenarios.runtime import TargetCapabilities, _bundle, _normalize


def _case(path, second_port):
    target = TargetCapabilities("fixture", "192.0.2.2", 80, (80, 81), frozenset(), instance_id="one")
    for i, port in enumerate((80, second_port), 1):
        case = path / f"window-{i:03}"
        case.mkdir(parents=True)
        row = dict(kind="connection", source_ip="192.0.2.1", destination_ip=target.host,
                   destination_port=port, transport="tcp", state="established",
                   timestamp=f"2026-03-05T00:00:0{i}Z")
        log = case / "activity.jsonl"
        log.write_text(json.dumps(row) + "\n", encoding="utf-8")
        raw = lab._raw_ref(log, "activity.jsonl", "jsonl")
        events = _normalize((row,), raw, target)
        observation = _bundle(events, raw)
        features = build_feature_bundle(observation, events)
        lab._write(case / "observation-bundle.json", observation)
        lab._write(case / "normalized-events.json", events)
        lab._write(case / "feature-bundle.json", features)
        lab._write(case / "detection-result.json", detect(features)[0])
    lab._correlate_docker_sequence(path, "fixture", None, lab._CaptureSession(path.name, ()))
    return [json.loads((path / f"window-{i:03}/context-feature-bundle.json").read_bytes()) for i in (1, 2)]


def test_second_window_cannot_change_local_features(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.vnext.scenarios.runtime._utc", lambda: "2026-03-05T00:00:05Z")
    first, second = _case(tmp_path / "same", 80)
    other, _ = _case(tmp_path / "different", 81)
    assert first == other
    network = next(g for g in second["groups"] if g["group_id"] == "network_context_v1")
    assert network["values"]["cross_window_recurrence"] == 0  # нет подтверждения порядка захватов


def test_context_precedes_capture_and_is_bound_to_generator_and_instance(monkeypatch):
    def fake_ip(name):
        assert name == lab.CONTAINERS["generator"]
        return "192.0.2.1"

    def fake_inspect(args, **kwargs):
        assert args[1] == "inspect" and args[-1] == lab.CONTAINERS["target-http"]
        return "one"

    monkeypatch.setattr(lab, "_container_ip", fake_ip)
    monkeypatch.setattr(lab, "command", fake_inspect)
    profile = lab._sequence_context("monitoring")
    target = {"target_id": "vnext-docker-target-http", "network_scope": "docker_internal", "instance_id": "one"}
    for fact in profile["facts"]:
        assert fact["subject_entity_id"] == lab._entity_id("ip", "192.0.2.1")
        allowed = fact["provenance"]["service_ids"]
        assert lab._service_entity_id(target, 8080) in allowed
        assert lab._service_entity_id(dict(target, instance_id="other"), 8080) not in allowed


@pytest.mark.parametrize("outcome", ["removed", "absent", "failed", "remaining"])
def test_cleanup_receipt_cannot_rewrite_prior_campaigns(tmp_path, monkeypatch, outcome):
    monkeypatch.setattr(lab, "ARTIFACT_ROOT", tmp_path)
    monkeypatch.setattr(lab, "environment", lambda: {})
    original = {"cleanup_status": "artifacts_saved_environment_running"}
    manifests = [tmp_path / "runs" / name / "example" / "manifest.json" for name in ("old", "new")]
    for file in manifests:
        file.parent.mkdir(parents=True)
        lab._write(file, original)
    calls = []

    def run(args, **kwargs):
        if args[1] == "compose":
            assert "down" in args
            calls.append(args)
            return CompletedProcess(args, 1 if outcome == "failed" else 0, "", "")
        assert "label=com.docker.compose.project=filin-vnext-lab" in args
        present = outcome != "absent" and (not calls or outcome == "remaining")
        identifier = "abcd filin-vnext-zeek" if args[1] == "ps" else "efgh"
        return CompletedProcess(args, 0, identifier + "\n" if present else "", "")

    monkeypatch.setattr(lab, "subprocess", SimpleNamespace(run=run))
    if outcome in {"failed", "remaining"}:
        with pytest.raises(RuntimeError, match="command failed|remain"):
            lab.down()
    else:
        lab.down()
    assert len(calls) == int(outcome != "absent")
    assert all(json.loads(p.read_bytes()) == original for p in manifests)
    receipt, = (tmp_path / "cleanup").glob("*.json")
    assert json.loads(receipt.read_bytes())["status"] == outcome


def test_image_project_label_does_not_establish_container_ownership(monkeypatch, tmp_path):
    monkeypatch.setattr(lab, "ARTIFACT_ROOT", tmp_path)

    def fake(args, **kwargs):
        assert args[1] in ("ps", "network")
        return "123 filin-b47-temp\n" if args[1] == "ps" else ""

    monkeypatch.setattr(lab, "command", fake)
    monkeypatch.setattr(lab, "compose", lambda *a: pytest.fail("unrelated container"))
    lab.down()
    receipt, = (tmp_path / "cleanup").glob("*.json")
    assert json.loads(receipt.read_bytes())["status"] == "absent"
