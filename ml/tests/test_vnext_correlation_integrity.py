"""Контрпримеры RT-01–03 на локальной телеметрии без сетевых вызовов."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from lab.vnext.labctl import _capture_order
from ml.tests.test_vnext_capture_order import pair as capture_pair
from tools.vnext.context import build_context_fact, build_context_profile
from tools.vnext.contracts import ContractError, canonical_bytes, canonical_digest
from tools.vnext.correlation import (
    build_attack_chain, build_incident_candidate, correlate, map_attack_evidence,
    validate_correlation_result,
)
from tools.vnext.detection import detect, validate_explanation
from tools.vnext.evidence import ClockBound, snapshot
from tools.vnext.features import build_feature_bundle
from tools.vnext.graph import attach_reasoning_nodes, build_interaction_graph, validate_interaction_graph
from tools.vnext.scenarios.runtime import TargetCapabilities, _bundle, _normalize, _service_entity_id
from tools.vnext.telemetry import validate_observation_bundle, with_digest


START = "2026-03-05T00:00:00Z"
END = "2026-03-05T00:00:10Z"
DOMAIN = "wave1-loopback"


def _sample(at, ports=(80,), source="192.0.2.1", http=None):
    rows = tuple(dict(kind="connection", source_ip=source, destination_ip="192.0.2.2",
                      destination_port=port, transport="tcp", state="established", timestamp=at)
                 for port in ports)
    if http is not None:
        rows = tuple(dict(row, kind="http", method="GET", path="/", status_code=http,
                          request_bytes=1, response_bytes=1) for row in rows)
    target = TargetCapabilities("test", "192.0.2.2", 80, ports, frozenset(), instance_id="one")
    digest = canonical_digest(rows)
    raw = {"evidence_id": "raw_" + digest, "artifact_type": "jsonl", "sha256": digest,
           "size_bytes": len(canonical_bytes(rows)), "locator": "raw/activity.jsonl"}
    with patch("tools.vnext.scenarios.runtime._utc", return_value=at):
        events = _normalize(rows, raw, target)
    return _bundle(events, raw), events


def _pipeline(first, second, *more, reverse_ids=None, epsilon=0):
    observations, windows = map(list, zip(first, second, *more))
    if reverse_ids is not None:
        # Меняется только служебное имя построителя. Время и записи неизменны.
        for i in range(256):
            obs = deepcopy(first[0])
            obs["aggregation"]["builder"] = f"builder{i}"
            observations[0] = with_digest(obs, id_field="bundle_id", id_prefix="obs")
            if (observations[0]["bundle_id"] > observations[1]["bundle_id"]) == reverse_ids:
                break
        else:
            pytest.fail("fixture must exercise the requested identifier order")
    clock = None if epsilon is None else {DOMAIN: ClockBound(DOMAIN, epsilon, snapshot(observations), "fixture")}
    graph = build_interaction_graph(observations, windows, clock_guarantees=clock)
    features = [build_feature_bundle(obs, events, historical_events=[e for w in windows[:index] for e in w])
                for index, (obs, events) in enumerate(zip(observations, windows))]
    return dict(observations=observations, features=features, detections=[detect(f)[0] for f in features],
                graph=graph, clock_guarantees=clock)


def _fact(subject, **changes):
    fields = dict(subject_entity_id=subject, fact_type="approved_scanner_role", value=True,
                  source="inventory", provenance={"record_ref": "asset/0"}, trust="DECLARED_HIGH_TRUST",
                  first_seen=START, last_seen=START)
    return build_context_fact(**(fields | changes))


def _subject(inputs):
    return next(e["source"] for e in inputs["graph"]["edges"] if e["edge_type"] == "CONNECTED_TO")


def _scores(result):
    return {h["hypothesis_id"]: h["support_score"] for h in result["hypotheses"]}


@pytest.mark.parametrize("reverse", [True, False])
def test_drift_uses_proven_order_even_when_first_digest_is_larger(reverse):
    inputs = _pipeline(_sample("2026-03-05T03:00:00+03:00"), _sample(END), reverse_ids=reverse)
    context = build_context_profile([_fact(_subject(inputs))], START)
    result = correlate(**inputs, context=context)
    assert result["contradictory_evidence"] == []
    assert _scores(result)["benign_monitoring"] == pytest.approx(.375)
    for key in ("observations", "features", "detections"):
        inputs[key].reverse()
        assert correlate(**inputs, context=context) == result


@pytest.mark.parametrize("start,epsilon", [(END, None), (END, 10), (START, 0), ("2026-03-04T23:59:55Z", 0)])
def test_ambiguous_last_window_cannot_grant_role_or_assert_drift(start, epsilon):
    second, events = _sample(END)
    second["window"]["start"] = start
    inputs = _pipeline(_sample(START), (with_digest(second, id_field="bundle_id", id_prefix="obs"), events),
                       epsilon=epsilon)
    result = correlate(**inputs, context=build_context_profile([_fact(_subject(inputs))], START))
    assert result["contradictory_evidence"] == []
    assert "benign_monitoring" not in _scores(result)
    assert any(u["kind"] == "latest_network_window_unproven" for u in result["unknowns"])


def test_historical_port_peak_is_not_current_drift():
    inputs = _pipeline(_sample(START, (80, 81, 82, 83, 84)), _sample("2026-03-05T00:00:05Z"), _sample(END))
    result = correlate(**inputs, context=build_context_profile([_fact(_subject(inputs))], START))
    assert result["contradictory_evidence"] == []


def test_reasoning_support_links_all_inputs_and_drift_the_new_window():
    inputs = _pipeline(_sample(START), _sample(END, (81,)), reverse_ids=True)
    result = correlate(**inputs, context=build_context_profile([_fact(_subject(inputs))], START))
    assert result["contradictory_evidence"][0]["observation_refs"] == [inputs["observations"][1]["bundle_id"]]
    incident = build_incident_candidate(result, map_attack_evidence(result), build_attack_chain(result))
    graph = attach_reasoning_nodes(inputs["graph"], result, incident)
    edge = next(e for e in graph["edges"] if e["source"] == incident["candidate_id"])
    assert set(edge["observation_ids"]) == {o["bundle_id"] for o in inputs["observations"]}


@pytest.fixture(scope="module")
def stable():
    return _pipeline(_sample(START), _sample(END), reverse_ids=False)


@pytest.mark.parametrize("changes", [
    {"value": False}, {"value": "false"}, {"value": 1}, {"trust": "UNKNOWN"},
    {"source": ""}, {"provenance": {}}, {"provenance": {"record_ref": "../asset"}},
    {"provenance": {"record_ref": "asset/0", "account": "other"}},
    {"provenance": {"record_ref": "asset/0", "namespace": "other"}},
    {"provenance": {"record_ref": "asset/0", "target_instance": "other"}},
    {"provenance": {"record_ref": "asset/0", "host": "other"}},
    {"provenance": {"record_ref": "asset/0", "service_ids": ["ent_" + "0"*64]}},
    {"first_seen": END, "last_seen": END},
    {"first_seen": "2026-03-03T00:00:00Z", "last_seen": "2026-03-03T00:00:00Z"},
    {"validity": {"from": START, "until": "2026-03-05T00:00:09Z"}},
])
def test_unusable_role_does_not_change_scores(stable, changes):
    fact = _fact(_subject(stable), **changes)
    profile = build_context_profile([fact], START)
    assert _scores(correlate(**stable, context=profile)) == _scores(correlate(**stable, context=None))


def test_foreign_role_cannot_downgrade_reconnaissance(stable):
    target = next(e["target"] for e in stable["graph"]["edges"] if e["edge_type"] == "CONNECTED_TO")
    role = build_context_profile([_fact(target)], START)
    assert _scores(correlate(**stable, context=role))["reconnaissance_progression"] == pytest.approx(.175)


def test_no_cross_subject_grant_in_mixed_aggregate():
    inputs = _pipeline(_sample(START), _sample(END, source="192.0.2.3"))
    role = build_context_profile([_fact(_subject(inputs))], START)
    assert "benign_monitoring" not in _scores(correlate(**inputs, context=role))


def test_conflicting_role_and_future_snapshot_cannot_authorize(stable):
    source = _subject(stable)
    for role in (build_context_profile([_fact(source), _fact(source, value=False)], START),
                 build_context_profile([_fact(source)], END)):
        assert "benign_monitoring" not in _scores(correlate(**stable, context=role))


def test_context_digest_must_cover_nested_fact(stable):
    role = build_context_profile([_fact(_subject(stable))], START)
    role["facts"][0]["provenance"]["record_ref"] = "asset/other"
    with pytest.raises(ContractError, match="digest"):
        correlate(**stable, context=with_digest(role, id_field="profile_id", id_prefix="context"))


def test_expected_relationship_requires_matching_service_scope(stable):
    source = _subject(stable)
    service = next(e["target"] for e in stable["graph"]["edges"] if e["edge_type"] == "ACCESSED_SERVICE")
    for ids, expected in (([service], .625), (["ent_" + "0"*64], .375), ([], .375)):
        relationship = _fact(source, fact_type="expected_communication_relationship",
                             provenance={"record_ref": "asset/1", "service_ids": ids})
        role = build_context_profile([_fact(source), relationship], START)
        assert _scores(correlate(**stable, context=role))["benign_monitoring"] == pytest.approx(expected)


def _http_detection(status, requests=1):
    observation, events = _sample(START, ports=(80,) * requests, http=status)
    return detect(build_feature_bundle(observation, events))


def test_http_200_separates_support_and_contradiction():
    result, explanation = _http_detection(200)
    row, = explanation["hypothesis_explanations"]
    items = {x["source_feature"]: x for x in explanation["evidence_items"]}
    error = items["http_behavior_v1.error_ratio"]["evidence_id"]
    fanout = items["http_behavior_v1.path_fanout"]["evidence_id"]
    assert row["contradicting_refs"] == [error]
    assert error not in row["supporting_refs"] and fanout in row["supporting_refs"]
    assert {error, fanout} <= set(result["hypotheses"][0]["evidence_refs"])


def test_neutral_evidence_stays_out_of_both_directions():
    _, explanation = _http_detection(400, 2)
    neutral = next(i for i in explanation["evidence_items"] if i["template_key"] == "benign_endpoint_health")
    assert neutral["direction"] == "context_only"
    assert all(neutral["evidence_id"] not in h["supporting_refs"] + h["contradicting_refs"]
               for h in explanation["hypothesis_explanations"])


@pytest.mark.parametrize("damage", ["direction", "missing", "unknown", "duplicate", "mislabeled"])
def test_resealed_explanation_is_checked_against_evidence(damage):
    result, explanation = _http_detection(200)
    row, = explanation["hypothesis_explanations"]
    if damage == "direction":
        row["supporting_refs"] = list(row["contradicting_refs"])
    elif damage == "missing":
        row["contradicting_refs"] = []
    elif damage == "unknown":
        row["contradicting_refs"] = ["foreign"]
    elif damage == "duplicate":
        row["supporting_refs"] *= 2
    elif damage == "mislabeled":
        row["taxonomy_node_id"] = "benign.authentication"
    with pytest.raises(ContractError, match="explanation"):
        validate_explanation(with_digest(explanation, id_field="explanation_id", id_prefix="explanation"), result)


def test_context_drift_only_contradicts_monitoring():
    inputs = _pipeline(_sample(START), _sample(END, (81, 82)))
    role = build_context_profile([_fact(_subject(inputs))], START)
    result = correlate(**inputs, context=role)
    contradiction, = result["contradictory_evidence"]
    mapping = map_attack_evidence(result)
    assert mapping["candidates"]
    assert all(contradiction["evidence_id"] not in candidate["contradictory_evidence"]
               for candidate in mapping["candidates"])
    result["hypotheses"][0]["evidence_refs"].append(contradiction["evidence_id"])
    with pytest.raises(ContractError, match="supporting"):
        validate_correlation_result(with_digest(result, id_field="correlation_id", id_prefix="correlation"))


def test_correlation_rejects_repeated_sources_and_inconsistent_extent(stable):
    result = correlate(**stable, context=None)
    altered = deepcopy(result)
    altered["supporting_evidence"][0]["time_extent"] = [END, END]
    with pytest.raises(ContractError, match="extent"):
        validate_correlation_result(with_digest(altered, id_field="correlation_id", id_prefix="correlation"),
                                    **{k: v for k, v in stable.items() if k != "clock_guarantees"})
    result["hypotheses"][0]["evidence_refs"] *= 2
    with pytest.raises(ContractError, match="duplicate|unique"):
        validate_correlation_result(with_digest(result, id_field="correlation_id", id_prefix="correlation"))


def test_foreign_incident_chain_is_rejected(stable):
    result = correlate(**stable, context=None)
    other = correlate(**_pipeline(_sample(START), _sample(END, (81,))), context=None)
    with pytest.raises(ContractError, match="chain"):
        build_incident_candidate(result, map_attack_evidence(result), build_attack_chain(other))


@pytest.mark.parametrize("build", [
    lambda o, e: validate_observation_bundle(o, events=e),
    lambda o, e: build_interaction_graph([o], [e]),
    build_feature_bundle,
])
def test_duplicate_event_cannot_multiply_evidence(build):
    observation, events = _sample(START)
    with pytest.raises(ContractError, match="duplicate"):
        build(observation, events * 2)


def test_feature_input_must_match_event_and_raw_digest():
    obs, events = _sample(START)
    _, other = _sample(START, (81,))
    with pytest.raises(ContractError, match="event reference"):
        build_feature_bundle(obs, other)
    obs["raw_evidence_refs"][0]["sha256"] = "0"*64
    with pytest.raises(ContractError, match="raw evidence"):
        build_feature_bundle(with_digest(obs, id_field="bundle_id", id_prefix="obs"), events)


def test_resealed_feature_group_cannot_claim_another_window(stable):
    inputs = deepcopy(stable)
    bundle = inputs["features"][0]
    group = bundle["groups"][0]
    group["provenance"]["observation_bundle_id"] = inputs["observations"][1]["bundle_id"]
    bundle["groups"][0] = with_digest(group)
    bundle = with_digest(bundle, id_field="feature_bundle_id", id_prefix="feature_bundle")
    with pytest.raises(ContractError, match="provenance"):
        detect(bundle)


def test_graph_rejects_foreign_observation_and_incomplete_relation(stable):
    graph = deepcopy(stable["graph"])
    graph["edges"][0]["observation_ids"] = ["obs_" + "0"*64]
    with pytest.raises(ContractError, match="observation"):
        validate_interaction_graph(with_digest(graph, id_field="graph_id", id_prefix="graph"))
    graph = deepcopy(stable["graph"])
    graph["edges"] = [e for e in graph["edges"] if e["edge_type"] != "PRECEDES"]
    with pytest.raises(ContractError, match="incomplete"):
        validate_interaction_graph(with_digest(graph, id_field="graph_id", id_prefix="graph"))


@pytest.mark.parametrize("start,end", [
    ("2026-03-05T00:00:00", "2026-03-05T00:00:00"),
    (END, END),
])
def test_missing_timezone_and_out_of_window_events_rejected(start, end):
    obs, events = _sample(START)
    obs["window"].update(start=start, end=end)
    with pytest.raises(ContractError, match="timezone|window"):
        build_feature_bundle(with_digest(obs, id_field="bundle_id", id_prefix="obs"), events)


@pytest.mark.parametrize("changes", [dict(instance_id="other"), dict(network_scope="other")])
def test_service_scope_includes_instance_and_namespace(stable, changes):
    target = TargetCapabilities("test", "192.0.2.2", 80, (80,), frozenset(),
                                **({"instance_id": "one"} | changes))
    fact = _fact(_subject(stable), provenance={"record_ref": "asset/0",
                                               "service_ids": [_service_entity_id(target, 80)]})
    result = correlate(**stable, context=build_context_profile([fact], START))
    assert "benign_monitoring" not in _scores(result)


def test_correlation_validation_requires_live_clock_for_precedence(stable):
    result = correlate(**stable, context=None)
    with pytest.raises(ContractError, match="clock"):
        validate_correlation_result(result, **{k: v for k, v in stable.items() if k != "clock_guarantees"})


def test_missing_event_time_cannot_prove_window_order():
    second, events = _sample(END)
    second["temporal_summary"]["event_time"] = None
    inputs = _pipeline(_sample(START), (with_digest(second, id_field="bundle_id", id_prefix="obs"), events))
    result = correlate(**inputs, context=None)
    assert not result["temporal_relations"]
    assert any(u.get("relation") == "UNKNOWN" for u in result["unknowns"])


def test_capture_order_can_disambiguate_equal_wall_time_and_reset_sequence(capture_pair):
    _, observations, windows = capture_pair
    order = _capture_order(*capture_pair)
    assert order is not None
    graph = build_interaction_graph(observations, windows, capture_order=order)
    features = [build_feature_bundle(o, e, historical_events=windows[0] if i else [])
                for i, (o, e) in enumerate(zip(observations, windows))]
    detections = [detect(f)[0] for f in features]
    at = observations[0]["window"]["start"]
    role = _fact(_subject({"graph": graph}), first_seen=at, last_seen=at)
    context = build_context_profile([role], at)
    result = correlate(observations[::-1], features, detections, graph, context, capture_order=order)
    assert not result["contradictory_evidence"]
    assert _scores(result)["benign_monitoring"] == pytest.approx(.375)


def test_reused_event_cannot_count_as_independent_recurrence():
    sample = _sample(START)
    with pytest.raises(ContractError, match="repeated event"):
        correlate(**_pipeline(sample, sample, reverse_ids=True), context=None)


def test_graph_edge_time_must_belong_to_linked_windows(stable):
    inputs = deepcopy(stable)
    graph = inputs["graph"]
    edge = next(e for e in graph["edges"] if e["edge_type"] == "ACCESSED_SERVICE")
    edge["last_seen"] = "2026-03-05T00:00:20Z"
    inputs["graph"] = with_digest(graph, id_field="graph_id", id_prefix="graph")
    with pytest.raises(ContractError, match="edge time"):
        correlate(**inputs, context=None)


def test_resealed_temporal_claim_must_be_complete(stable):
    result = correlate(**stable, context=None)
    result["temporal_relations"] = []
    with pytest.raises(ContractError, match="incomplete"):
        validate_correlation_result(with_digest(result, id_field="correlation_id", id_prefix="correlation"),
                                    **stable)


def test_detection_order_must_match_graph_support():
    samples = [_sample(START), _sample(END)]
    args = _pipeline(*samples)
    args["context"] = None
    for swap in (False, True):
        detections = args["detections"][::-1] if swap else args["detections"]
        args["graph"] = build_interaction_graph(args["observations"], [e for _, e in samples],
                                                detections, clock_guarantees=args["clock_guarantees"])
        if swap:
            with pytest.raises(ContractError, match="graph detection"):
                correlate(**args)
        else:
            assert correlate(**args)["correlation_id"]
