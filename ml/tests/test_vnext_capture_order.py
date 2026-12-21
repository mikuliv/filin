"""Проверка границ сеанса и происхождения на синтетических записях."""
from copy import deepcopy
import json

import pytest

from lab.vnext import labctl as lab
from tools.vnext.context import stream_fitness
from tools.vnext.contracts import ContractError
from tools.vnext.correlation import correlate, validate_correlation_result
from tools.vnext.detection import detect
from tools.vnext.evidence import ClockBound, interval_relation, parse_time, snapshot
from tools.vnext.features import build_feature_bundle
from tools.vnext.graph import build_interaction_graph, validate_interaction_graph
from tools.vnext.telemetry import with_digest


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(lab, "ARTIFACT_ROOT", tmp_path)
    observations, events, receipts = [], [], []
    for i in range(2):
        run = f"session/w{i}"
        root = tmp_path / "runs" / run
        for folder in ("capture", "zeek"):
            (root / folder).mkdir(parents=True)
        pcap = root / "capture/traffic.pcap"
        pcap.write_bytes(bytes([i]))  # непрозрачный заменитель файла, без запуска Zeek
        row = {"ts": 1700000000, "id.orig_h": "192.0.2.1", "id.resp_h": "192.0.2.2",
               "id.orig_p": 50000+i, "id.resp_p": 80, "proto": "tcp", "orig_pkts": 1}
        (root / "zeek/conn.log").write_text(json.dumps(row)+"\n")
        target = {"target_id": "local", "instance_id": "one", "network_scope": "docker_internal"}
        (root / "generator-result.json").write_text(json.dumps({"target_capabilities": target}))
        rows, obs, raw = lab.normalize(root, row["id.orig_h"], row["id.resp_h"], False)
        observations.append(obs)
        events.append(rows)
        capture = {"sensor": "one/epoch0", "closed": True, "interface": "eth0",
                   "start_ns": 10*i, "stop_ns": 10*i+5, "pcap": raw["pcap"]["locator"],
                   "pcap_sha256": lab.sha256(pcap)}
        receipts.append({"capture": capture, "run_id": run, "docker_network": lab.NETWORK,
                         "observation_bundle_digest": obs["canonical_digest"],
                         "pcap_sha256": lab.sha256(pcap),
                         "zeek_log_digests": {"conn.log": raw["logs"][0]["sha256"]}})
    return lab._CaptureSession("session", tuple(receipts)), observations, events


def test_equal_wall_times_capture_only_and_replay(pair):
    live, obs, rows = pair
    order = lab._capture_order(*pair)
    graph = build_interaction_graph(obs, rows, capture_order=order)
    assert graph == build_interaction_graph(obs[::-1], rows[::-1], capture_order=order)
    features = [build_feature_bundle(o, e, interaction_graph=graph) for o, e in zip(obs, rows)]
    detections = [detect(bundle)[0] for bundle in features]
    result = correlate(obs, features, detections, graph, None, capture_order=order)
    assert result["temporal_relations"][0]["left"] == obs[0]["bundle_id"]
    assert result["temporal_policy"]["clock_epsilon_seconds"] is None
    with pytest.raises(ContractError):
        validate_correlation_result(result, graph=graph, observations=obs)
    with pytest.raises(ContractError):
        correlate(obs, features, detections, graph, None)
    with pytest.raises(ContractError):
        build_interaction_graph(obs, rows, capture_order=order, clock_guarantees={
            lab.NETWORK: ClockBound(lab.NETWORK, 0, snapshot(obs), "synthetic")})
    forged = deepcopy(result)
    forged["temporal_relations"][0]["basis"]["captures"][0]["records"][0]["digest"] = "0"*64
    with pytest.raises(ContractError):
        validate_correlation_result(with_digest(forged), graph=graph, observations=obs, capture_order=order)
    assert lab._capture_order({"verified": True}, obs, rows) is None
    assert lab._capture_order(lab._CaptureSession("restart", live.receipts), obs, rows) is None
    with pytest.raises(ContractError):
        build_interaction_graph(obs[:1], rows[:1], capture_order=order)


@pytest.mark.parametrize("change", [{"closed": False}, {"start_ns": 5}, {"start_ns": 4},
                                     {"sensor": "one/epoch1"}, {"interface": "eth1"}])
def test_unproven_scope(pair, change):
    live, obs, rows = pair
    live.receipts[1]["capture"].update(change)
    assert lab._capture_order(*pair) is None
    graph = build_interaction_graph(obs, rows, clock_epsilon_seconds=0, clock_guarantees={
        lab.NETWORK: {"domain": lab.NETWORK, "verified": True, "scope": "event_time", "epsilon_seconds": 0}})
    assert graph["unknown_temporal_pairs"][0]["relation"] == "UNKNOWN"


@pytest.mark.parametrize("name", ["capture/traffic.pcap", "zeek/conn.log"])
def test_changed_input(pair, name):
    (lab.ARTIFACT_ROOT / "runs/session/w0" / name).write_bytes(b"changed")
    with pytest.raises(ValueError):
        lab._capture_order(*pair)


def test_contradiction_and_cycle(pair):
    _, obs, rows = pair
    graph = build_interaction_graph(obs, rows, capture_order=lab._capture_order(*pair))
    edge = next(e for e in graph["edges"] if e["edge_type"] == "PRECEDES")
    graph["unknown_temporal_pairs"].append({"left": edge["source"], "right": edge["target"], "relation": "UNKNOWN"})
    with pytest.raises(ContractError, match="contradictory"):
        validate_interaction_graph(with_digest(graph))
    graph["unknown_temporal_pairs"].clear()
    graph["edges"].append({**edge, "source": edge["target"], "target": edge["source"]})
    with pytest.raises(ContractError):
        validate_interaction_graph(with_digest(graph))


def test_relative_bound_offsets_delay_and_overlap():
    a = parse_time("2026-01-01T01:00:00+01:00")
    b = parse_time("2026-01-01T00:00:00.001000Z")
    assert interval_relation((a, a), (b, b), .001) != "PRECEDES"
    assert interval_relation((a, a), (b, b), .000999) == "PRECEDES"
    assert interval_relation((a, b), (a, b), 0) == "OVERLAP_UNKNOWN"
    assert interval_relation((a, a), (b, b), None) == "UNKNOWN"
    assert stream_fitness(a.isoformat(), "2026-01-02T00:00:00Z", b.isoformat(), 0) == "TOO_LATE"
    assert stream_fitness(a.isoformat(), b.isoformat(), None, 0) == "NOT_APPLICABLE"


def test_missing_records_and_application_log(pair):
    live, obs, rows = pair
    assert lab._capture_order(live, obs, [[], rows[1]]) is None
    mixed = deepcopy(rows)
    mixed[0][0]["event_type"] = "auth.attempt"
    assert lab._capture_order(live, obs, mixed) is None
    assert lab._capture_order(live, obs, rows + rows[:1]) is None


def test_resealed_wrong_offset(pair):
    live, obs, rows = pair
    event = rows[0][0]
    event["provenance"]["raw_evidence"]["record_offset"] = 20
    event = with_digest(event, id_field="event_id", id_prefix="evt")
    rows[0] = [event]
    obs[0]["event_refs"] = [{"event_id": event["event_id"], "canonical_digest": event["canonical_digest"]}]
    obs[0] = with_digest(obs[0], id_field="bundle_id", id_prefix="obs")
    live.receipts[0]["observation_bundle_digest"] = obs[0]["canonical_digest"]
    with pytest.raises(ValueError):
        lab._capture_order(*pair)


def test_clock_scope_cannot_be_extended(pair):
    _, obs, rows = pair
    bound = ClockBound(lab.NETWORK, 0, snapshot(obs[:1]), "synthetic")
    graph = build_interaction_graph(obs, rows, clock_guarantees={lab.NETWORK: bound})
    assert graph["unknown_temporal_pairs"][0]["relation"] == "UNKNOWN"
