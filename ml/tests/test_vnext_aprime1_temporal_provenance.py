"""Негативные и перестановочные регрессии исправлений A′.1."""
from __future__ import annotations

from copy import deepcopy
from itertools import permutations

import pytest

from tools.vnext.evidence import ClockBound, snapshot

from tools.vnext.contracts import ContractError, validate_json_schema_instance
from tools.vnext.correlation import correlate, validate_correlation_result
from tools.vnext.detection import detect
from tools.vnext.evidence import assert_no_self_support, derived_evidence_id, parse_time, to_iso, validate_evidence_graph
from tools.vnext.features import build_feature_bundle
from tools.vnext.graph import build_interaction_graph
from tools.vnext.scenarios.registry import load_wave1_registry
from tools.vnext.scenarios.runtime import WAVE1_CLOCK_GUARANTEE, run_smoke
from tools.vnext.telemetry import with_digest


def _retime(observation, events, start: str, end: str, domain: str = "verified-clock"):
    sealed_events = []
    for event in events:
        event_base = {key: deepcopy(value) for key, value in event.items() if key not in {"event_id", "canonical_digest"}}
        event_base["temporal"]["event_timestamp"] = end
        event_base["temporal"]["ingest_timestamp"] = end
        event_base["temporal"]["ordering"]["domain"] = domain
        sealed_events.append(with_digest(event_base, id_field="event_id", id_prefix="evt"))
    base = {key: deepcopy(value) for key, value in observation.items() if key not in {"bundle_id", "canonical_digest"}}
    base["window"] = {"start": start, "end": end, "ordering_domain": domain}
    canonical_end = to_iso(parse_time(end))
    base["temporal_summary"] = {"event_time": canonical_end, "ingest_time": canonical_end}
    base["event_refs"] = [{"event_id": row["event_id"], "canonical_digest": row["canonical_digest"]} for row in sealed_events]
    return with_digest(base, id_field="bundle_id", id_prefix="obs"), sealed_events


def _three_windows():
    definition = next(row for row in load_wave1_registry()["scenarios"] if row["scenario_id"] == "scenario_health_checks")
    samples = [run_smoke(definition, seed=100 + index) for index in range(3)]
    pairs = [
        _retime(samples[0]["observation_bundle"], samples[0]["events"], "2026-01-01T05:00:00+05:00", "2026-01-01T05:00:01+05:00"),
        _retime(samples[1]["observation_bundle"], samples[1]["events"], "2025-12-31T19:00:10-05:00", "2025-12-31T19:00:11-05:00"),
        _retime(samples[2]["observation_bundle"], samples[2]["events"], "2026-01-01T00:00:20Z", "2026-01-01T00:00:21Z"),
    ]
    return [row[0] for row in pairs], [row[1] for row in pairs]


def _verified_guarantee(observations):
    return {"verified-clock": ClockBound("verified-clock", 0.1, snapshot(observations), "synthetic")}


def _pipeline(observations, events, *, guarantee=None):
    graph = build_interaction_graph(observations, events, clock_guarantees=guarantee)
    features = [build_feature_bundle(observation, window, interaction_graph=graph) for observation, window in zip(observations, events)]
    detections = [detect(bundle)[0] for bundle in features]
    result = correlate(observations, features, detections, graph, None, clock_guarantees=guarantee)
    return graph, features, detections, result


def _logical_relations(value):
    return {(row["relation"], row["left"], row["right"]) for row in value}


def test_all_six_permutations_have_identical_temporal_semantics():
    observations, events = _three_windows()
    expected_graph = expected_correlation = expected_result = None
    for order in permutations(range(3)):
        ordered_observations = [observations[index] for index in order]
        ordered_events = [events[index] for index in order]
        graph, _, _, result = _pipeline(ordered_observations, ordered_events, guarantee=_verified_guarantee(observations))
        graph_relations = _logical_relations([
            {"relation": "PRECEDES", "left": row["source"], "right": row["target"]}
            for row in graph["edges"] if row["edge_type"] == "PRECEDES"
        ])
        correlation_relations = _logical_relations(result["temporal_relations"])
        if expected_result is None:
            expected_graph, expected_correlation, expected_result = graph_relations, correlation_relations, result
        assert graph_relations == expected_graph
        assert correlation_relations == expected_correlation
        assert result == expected_result


def test_explicit_epsilon_does_not_bypass_missing_or_unverified_guarantee():
    observations, events = _three_windows()
    graph = build_interaction_graph(observations, events, clock_epsilon_seconds=0.1)
    assert not [row for row in graph["edges"] if row["edge_type"] == "PRECEDES"]
    _, _, _, result = _pipeline(observations, events, guarantee={"verified-clock": {**WAVE1_CLOCK_GUARANTEE, "domain": "verified-clock"}})
    assert result["temporal_relations"] == []
    assert result["temporal_policy"]["clock_epsilon_seconds"] is None


def test_incompatible_clock_domains_remain_unknown_with_epsilon():
    observations, events = _three_windows()
    observations[2], events[2] = _retime(observations[2], events[2], observations[2]["window"]["start"], observations[2]["window"]["end"], "other-clock")
    guarantees = {**_verified_guarantee(observations), "other-clock": {"domain": "other-clock", "scope": "event_time", "verified": True, "epsilon_seconds": 0.1}}
    graph = build_interaction_graph(observations, events, clock_guarantees=guarantees, clock_epsilon_seconds=0.1)
    assert not [row for row in graph["edges"] if row["edge_type"] == "PRECEDES"]


def test_utc_offsets_produce_canonical_non_reversed_time_range():
    observations, events = _three_windows()
    _, _, _, result = _pipeline(observations, events)
    assert result["time_range"] == {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:00:21Z"}
    assert parse_time(result["time_range"]["start"]) <= parse_time(result["time_range"]["end"])


def test_forged_detection_feature_link_is_rejected():
    observations, events = _three_windows()
    graph, features, detections, _ = _pipeline(observations, events)
    forged_base = {key: deepcopy(value) for key, value in detections[0].items() if key not in {"result_id", "canonical_digest"}}
    forged_base["feature_bundle_ref"] = {
        "feature_bundle_id": features[1]["feature_bundle_id"],
        "canonical_digest": features[1]["canonical_digest"],
    }
    forged = with_digest(forged_base, id_field="result_id", id_prefix="detection")
    with pytest.raises(ContractError, match="provenance|duplicate"):
        correlate(observations, features, [forged, *detections[1:]], graph, None)


def test_tampered_feature_digest_is_rejected():
    observations, events = _three_windows()
    graph, features, detections, _ = _pipeline(observations, events)
    features[0]["groups"][0]["values"]["event_count"] = 999
    with pytest.raises(ContractError, match="digest"):
        correlate(observations, features, detections, graph, None)


@pytest.mark.parametrize("links", [
    {"a": ["a"]},
    {"a": ["b"], "b": ["a"]},
    {"a": ["b"], "b": ["c"], "c": ["a"]},
])
def test_transitive_evidence_cycles_are_rejected(links):
    items = [
        {"evidence_id": key, "derived_from": [{"ref_type": "correlation_evidence", "evidence_id": target} for target in targets]}
        for key, targets in links.items()
    ]
    with pytest.raises(ContractError, match="cyclic"):
        validate_evidence_graph(items)


def test_missing_internal_evidence_reference_is_rejected():
    with pytest.raises(ContractError, match="unresolved"):
        validate_evidence_graph([{"evidence_id": "a", "derived_from": [{"ref_type": "correlation_evidence", "evidence_id": "missing"}]}])


def test_indirect_hypothesis_self_support_is_rejected():
    items = [
        {"evidence_id": "feature", "evidence_type": "feature", "derived_from": [{"evidence_id": "aggregate"}]},
        {"evidence_id": "aggregate", "evidence_type": "hypothesis", "linked_hypothesis": "same-hypothesis"},
    ]
    with pytest.raises(ContractError, match="self-referential"):
        assert_no_self_support(["feature"], items, "same-hypothesis")


def test_long_acyclic_evidence_chain_is_checked_without_recursion():
    length = 2000
    items = [
        {"evidence_id": f"e{index}", "derived_from": [{"ref_type": "correlation_evidence", "evidence_id": f"e{index + 1}"}]}
        for index in range(length - 1)
    ]
    items.append({"evidence_id": f"e{length - 1}", "derived_from": [{"ref_type": "feature_bundle", "feature_bundle_id": "source"}]})
    validate_evidence_graph(items)


def test_runtime_correlation_validator_rejects_cyclic_derived_from():
    observations, events = _three_windows()
    _, _, _, result = _pipeline(observations, events)
    left = "cev_" + "a" * 64
    right = "cev_" + "b" * 64
    base = {key: deepcopy(value) for key, value in result.items() if key not in {"correlation_id", "canonical_digest"}}
    base["supporting_evidence"] = [
        {"evidence_id": left, "kind": "cycle", "value": 1, "derived_from": [{"ref_type": "correlation_evidence", "evidence_id": right}], "observation_refs": [], "time_extent": None},
        {"evidence_id": right, "kind": "cycle", "value": 2, "derived_from": [{"ref_type": "correlation_evidence", "evidence_id": left}], "observation_refs": [], "time_extent": None},
    ]
    base["contradictory_evidence"] = []
    base["hypotheses"] = []
    forged = with_digest(base, id_field="correlation_id", id_prefix="correlation")
    with pytest.raises(ContractError, match="cyclic"):
        validate_correlation_result(forged)


def test_interaction_graph_v2_schema_rejects_empty_graph():
    with pytest.raises(ContractError):
        validate_json_schema_instance("interaction_graph_v2.schema.json", {
            "schema_version": "interaction_graph_v2", "graph_id": "graph_" + "0" * 64,
            "nodes": [], "edges": [], "unknown_temporal_pairs": [], "source_observations": [],
            "docker_evidence_refs": [], "semantic_policy_version": "1.1.0", "canonical_digest": "0" * 64,
        })


def test_derived_evidence_requires_origin_but_primary_raw_does_not_use_this_api():
    with pytest.raises(ContractError, match="provenance"):
        derived_evidence_id("cev", "feature", 1, [])


def test_duplicate_observation_is_rejected_without_unbounded_processing():
    observations, events = _three_windows()
    with pytest.raises(ContractError, match="unique"):
        build_interaction_graph([observations[0], observations[0]], [events[0], events[0]])
