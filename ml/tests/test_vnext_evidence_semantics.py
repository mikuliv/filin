"""Регрессионные проверки семантики свидетельств, времени и происхождения A′.

Каждый тест привязан к подтверждённому дефекту D1–D7 реестра
(filin-evidence-semantics-design-k3.md §1) и к дефекту PRECEDES в
build_interaction_graph. До реализации A′ эти тесты воспроизводят дефекты
(падают); после реализации фиксируют новый инвариант.
"""
from __future__ import annotations

from copy import deepcopy

import pytest

from tools.vnext.evidence import ClockBound, snapshot

from tools.vnext.contracts import ContractError, canonical_digest
from tools.vnext.correlation import build_attack_chain, build_incident_candidate, correlate, map_attack_evidence
from tools.vnext.detection import detect
from tools.vnext.evidence import (
    SEMANTIC_POLICY_VERSION, dependency_classes, derived_evidence_id, interval_relation, parse_time,
)
from tools.vnext.features import build_feature_bundle
from tools.vnext.graph import attach_reasoning_nodes, build_interaction_graph, validate_interaction_graph
from tools.vnext.scenarios.registry import load_wave1_registry
from tools.vnext.scenarios.runtime import WAVE1_CLOCK_GUARANTEE, run_smoke
from tools.vnext.telemetry import with_digest


def _samples(scenario: str = "scenario_service_discovery"):
    definition = next(row for row in load_wave1_registry()["scenarios"] if row["scenario_id"] == scenario)
    return [run_smoke(definition) for _ in range(2)]


def _pipeline(scenario: str = "scenario_service_discovery", **graph_kwargs):
    samples = _samples(scenario)
    observations = [row["observation_bundle"] for row in samples]
    events = [row["events"] for row in samples]
    graph = build_interaction_graph(observations, events, **graph_kwargs)
    features = [build_feature_bundle(obs, ev, historical_events=events[0] if index else [], interaction_graph=graph) for index, (obs, ev) in enumerate(zip(observations, events))]
    detections = [detect(row)[0] for row in features]
    return samples, observations, events, graph, features, detections


def _set_group(bundle, group_id: str, values: dict[str, float]):
    result = deepcopy(bundle)
    group = next(row for row in result["groups"] if row["group_id"] == group_id)
    group["status"] = "AVAILABLE"; group["values"].update(values)
    sealed_group = with_digest({key: value for key, value in group.items() if key != "canonical_digest"})
    result["groups"] = [sealed_group if row["group_id"] == group_id else row for row in result["groups"]]
    return with_digest({key: value for key, value in result.items() if key not in {"feature_bundle_id", "canonical_digest"}}, id_field="feature_bundle_id", id_prefix="feature_bundle")


def _redetect(features):
    return [detect(row)[0] for row in features]


def _rebuild(observations, events):
    graph = build_interaction_graph(observations, events)
    features = [build_feature_bundle(obs, ev, historical_events=events[0] if index else [], interaction_graph=graph) for index, (obs, ev) in enumerate(zip(observations, events))]
    return graph, features, _redetect(features)


def _verified_guarantee(observations, domain="wave1-loopback", epsilon=0.001):
    return {domain: ClockBound(domain, epsilon, snapshot(observations), "synthetic")}


def _retime(observation, events, start: str, end: str):
    sealed_events = []
    for event in events:
        event_base = {key: deepcopy(value) for key, value in event.items() if key not in {"event_id", "canonical_digest"}}
        event_base["temporal"]["event_timestamp"] = end
        event_base["temporal"]["ingest_timestamp"] = end
        sealed_events.append(with_digest(event_base, id_field="event_id", id_prefix="evt"))
    base = {key: deepcopy(value) for key, value in observation.items() if key not in {"bundle_id", "canonical_digest"}}
    base["window"] = {**base["window"], "start": start, "end": end}
    base["temporal_summary"] = {"event_time": end, "ingest_time": end}
    base["event_refs"] = [{"event_id": row["event_id"], "canonical_digest": row["canonical_digest"]} for row in sealed_events]
    return with_digest(base, id_field="bundle_id", id_prefix="obs"), sealed_events


def _retime_windows(observations, events, ranges):
    pairs = [_retime(observation, window, start, end) for observation, window, (start, end) in zip(observations, events, ranges)]
    return [row[0] for row in pairs], [row[1] for row in pairs]


# --- D1: самоссылочное свидетельство гипотезы ---------------------------------

def test_d1_detection_hypotheses_never_reference_self_derived_evidence():
    _, _, _, _, features, _ = _pipeline("scenario_credential_brute_force")
    result, explanation = detect(features[0])
    items = {item["evidence_id"]: item for item in explanation["evidence_items"]}
    for hypothesis in result["hypotheses"]:
        for ref in hypothesis["evidence_refs"]:
            item = items.get(ref)
            assert item is not None
            assert not (item["evidence_type"] == "hypothesis" and item["linked_hypothesis"] == hypothesis["taxonomy_node_id"]), \
                "D1: гипотеза не должна подтверждаться свидетельством из собственной оценки"
    assert not [item for item in explanation["evidence_items"] if item["evidence_type"] == "hypothesis"]


# --- D2: temporal_relations корреляции не строятся из порядка списка ----------

def test_d2_correlation_precedes_requires_proven_order_not_list_position():
    _, observations, events, _, _, _ = _pipeline("scenario_health_checks")
    observations, events = _retime_windows(observations, events, [
        ("2026-01-01T00:00:10Z", "2026-01-01T00:00:20Z"),
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:05Z"),
    ])
    graph, features, detections = _rebuild(observations, events)
    result = correlate(observations, features, detections, graph, None)
    assert result["temporal_relations"] == [], "D2: PRECEDES не выводится из позиции во входном списке"
    assert any({row.get("left"), row.get("right")} == {item["bundle_id"] for item in observations} for row in result["unknowns"])


def test_d2_correlation_precedes_with_declared_epsilon_carries_basis():
    _, observations, events, _, _, _ = _pipeline("scenario_health_checks")
    observations, events = _retime_windows(observations, events, [
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:05Z"),
        ("2026-01-01T00:00:10Z", "2026-01-01T00:00:20Z"),
    ])
    graph, features, detections = _rebuild(observations, events)
    guarantees = _verified_guarantee(observations, epsilon=1.0)
    result = correlate(observations, features, detections, graph, None, clock_epsilon_seconds=1.0, clock_guarantees=guarantees)
    assert len(result["temporal_relations"]) == 1
    relation = result["temporal_relations"][0]
    assert relation["relation"] == "PRECEDES" and relation["basis"]["epsilon_seconds"] == 1.0
    assert result["temporal_policy"]["clock_epsilon_seconds"] == 1.0


# --- D3: attack chain не подменяет шаблон наблюдаемым порядком -----------------

def test_d3_attack_chain_marks_template_order_as_hypothesis_only():
    _, observations, _, graph, features, detections = _pipeline()
    features = [_set_group(row, "network_context_v1", {"port_fan_out": 6, "cross_window_recurrence": 1, "endpoint_stability": 0.2, "new_target_ratio": 0, "historical_target_overlap": 1}) for row in features]
    detections = _redetect(features)
    correlation = correlate(observations, features, detections, graph, None)
    chain = build_attack_chain(correlation)
    assert chain["schema_version"] == "attack_chain_hypothesis_v2"
    assert chain["template_order"]["hypothesis_only"] is True
    assert all("temporal_extent" in stage for stage in chain["stages"])
    assert all(link["relation"] in {"PRECEDES", "SIMULTANEOUS", "OVERLAP_UNKNOWN", "UNKNOWN"} for link in chain["temporal_links"])


# --- D4: lateral activity требует совместимой сущности и доказанного времени ---

def test_d4_lateral_requires_connecting_entity_and_proven_time():
    _, observations, _, graph, features, detections = _pipeline("scenario_credential_brute_force")
    result = correlate(observations, features, detections, graph, None, clock_epsilon_seconds=1.0)
    lateral = [row for row in result["hypotheses"] if row["hypothesis_id"] == "possible_lateral_activity"]
    assert not lateral, "D4: без доказанного порядка правило не должно срабатывать"
    assert any(row.get("kind") == "lateral_temporal_order_unproven" for row in result["unknowns"])


# --- D5: идентификаторы свидетельств корреляции зависят от содержимого ---------

def test_d5_correlation_evidence_ids_are_content_and_provenance_derived():
    _, observations, _, graph, features, detections = _pipeline()
    low = [_set_group(row, "network_context_v1", {"port_fan_out": 3, "cross_window_recurrence": 0.5, "endpoint_stability": 0.2, "new_target_ratio": 0, "historical_target_overlap": 1}) for row in features]
    high = [_set_group(row, "network_context_v1", {"port_fan_out": 8, "cross_window_recurrence": 0.5, "endpoint_stability": 0.2, "new_target_ratio": 0, "historical_target_overlap": 1}) for row in features]
    first = correlate(observations, low, _redetect(low), graph, None)
    second = correlate(observations, high, _redetect(high), graph, None)
    first_ids = {row["kind"]: row["evidence_id"] for row in first["supporting_evidence"]}
    second_ids = {row["kind"]: row["evidence_id"] for row in second["supporting_evidence"]}
    assert first_ids["network_context"] != second_ids["network_context"], "D5: разное содержимое не может делить ID"
    assert all(row["evidence_id"].startswith(("cev_", "ccx_")) for row in first["supporting_evidence"])
    repeat = correlate(observations, low, _redetect(low), graph, None)
    assert repeat == first, "детерминированный повтор обязан воспроизводить ID"


# --- D6: CONTRADICTS привязывается к источнику противоречия -------------------

def test_d6_contradicts_edge_anchors_to_contradiction_source_observation():
    _, observations, _, graph, features, detections = _pipeline("scenario_health_checks")
    features = [_set_group(row, "network_context_v1", {"port_fan_out": 10, "cross_window_recurrence": 0, "endpoint_stability": 0.1, "new_target_ratio": 1, "historical_target_overlap": 0}) for row in features]
    detections = _redetect(features)
    from tools.vnext.context import build_context_fact, build_context_profile
    source = next(e["source"] for e in graph["edges"] if e["edge_type"] == "CONNECTED_TO")
    stamp = observations[0]["window"]["start"]
    fact = build_context_fact(source, "approved_scanner_role", True, source="engineering_asset_registry", provenance={"record_ref": "asset/1"}, trust="DECLARED_HIGH_TRUST", first_seen=stamp, last_seen=stamp)
    context = build_context_profile([fact], stamp)
    correlation = correlate(observations, features, detections, graph, context,
                            clock_guarantees=_verified_guarantee(observations))
    assert correlation["contradictory_evidence"]
    mapping = map_attack_evidence(correlation)
    chain = build_attack_chain(correlation)
    incident = build_incident_candidate(correlation, mapping, chain)
    reasoning = attach_reasoning_nodes(graph, correlation, incident)
    contradicts = [row for row in reasoning["edges"] if row["edge_type"] == "CONTRADICTS"]
    expected_targets = {ref for row in correlation["contradictory_evidence"] for ref in row["observation_refs"]}
    assert contradicts and {row["target"] for row in contradicts} <= expected_targets, \
        "D6: CONTRADICTS указывает на наблюдение-источник противоречия"


# --- D7: свидетельства корреляции несут происхождение и экстент ---------------

def test_d7_correlation_evidence_carries_provenance_and_time_extent():
    _, observations, _, graph, features, detections = _pipeline()
    features = [_set_group(row, "network_context_v1", {"port_fan_out": 6, "cross_window_recurrence": 1, "endpoint_stability": 0.2, "new_target_ratio": 0, "historical_target_overlap": 1}) for row in features]
    detections = _redetect(features)
    result = correlate(observations, features, detections, graph, None)
    assert result["supporting_evidence"]
    for row in result["supporting_evidence"]:
        assert row["derived_from"], "D7: свидетельство обязано ссылаться на входные объекты"
        assert "time_extent" in row and "observation_refs" in row


# --- Дефект графа: PRECEDES по индексу входного списка -------------------------

def test_graph_precedes_requires_proven_order_not_list_index():
    _, observations, events, _, _, _ = _pipeline("scenario_health_checks")
    observations, events = _retime_windows(observations, events, [
        ("2026-01-01T00:00:10Z", "2026-01-01T00:00:20Z"),
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:05Z"),
    ])
    graph = build_interaction_graph(observations, events)
    assert not [row for row in graph["edges"] if row["edge_type"] == "PRECEDES"], \
        "ребро PRECEDES не создаётся из индекса списка без доказанного порядка"
    assert graph["unknown_temporal_pairs"]


def test_graph_precedes_with_declared_clock_guarantee_carries_basis():
    _, observations, events, _, _, _ = _pipeline("scenario_health_checks")
    observations, events = _retime_windows(observations, events, [
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:05Z"),
        ("2026-01-01T00:00:10Z", "2026-01-01T00:00:20Z"),
    ])
    graph = build_interaction_graph(observations, events, clock_guarantees=_verified_guarantee(observations))
    precedes = [row for row in graph["edges"] if row["edge_type"] == "PRECEDES"]
    assert precedes and all(row["basis"]["basis_kind"] == "event_time_extent" for row in precedes)
    assert all(row["basis"]["epsilon_seconds"] == WAVE1_CLOCK_GUARANTEE["epsilon_seconds"] for row in precedes)
    assert all(row["basis"]["ordering_domain"] == "wave1-loopback" for row in precedes)
    validate_interaction_graph(graph)


# --- Временная модель: watermark и пакетный режим ------------------------------

def test_batch_mode_without_watermark_is_not_late():
    _, observations, _, graph, features, detections = _pipeline("scenario_health_checks")
    result = correlate(observations, features, detections, graph, None)
    assessment = {row["bundle_id"]: row for row in result["stream_assessment"]}
    assert all(row["stream_fitness"] == "NOT_APPLICABLE" for row in assessment.values()), \
        "отсутствие watermark в пакетном режиме не означает опоздание"
    assert all(row["offline_eligible"] for row in assessment.values())


def test_streaming_too_late_keeps_offline_eligibility():
    _, observations, events, _, _, _ = _pipeline("scenario_health_checks")
    observations, events = _retime_windows(observations, events, [
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:05Z"),
        ("2026-01-01T00:10:00Z", "2026-01-01T00:10:05Z"),
    ])
    graph, features, detections = _rebuild(observations, events)
    result = correlate(observations, features, detections, graph, None,
                       allowed_lateness_seconds=5, watermark="2026-01-01T00:10:05Z")
    assessment = {row["bundle_id"]: row for row in result["stream_assessment"]}
    assert assessment[observations[0]["bundle_id"]]["stream_fitness"] == "TOO_LATE"
    assert assessment[observations[0]["bundle_id"]]["offline_eligible"] is True, \
        "TOO_LATE не дисквалифицирует достоверное историческое событие из офлайн-анализа"
    assert assessment[observations[1]["bundle_id"]]["stream_fitness"] == "ON_TIME"


def test_interval_relation_uses_normalized_instants_not_strings():
    left = (parse_time("2026-01-01T05:00:00+05:00"), parse_time("2026-01-01T05:00:01+05:00"))
    right = (parse_time("2026-01-01T00:00:05Z"), parse_time("2026-01-01T00:00:06Z"))
    assert interval_relation(left, right, 1.0) == "PRECEDES", "сравнение нормализованных моментов, а не ISO-строк"
    long_left = (parse_time("2026-01-01T00:00:00Z"), parse_time("2026-01-01T00:00:10Z"))
    long_right = (parse_time("2026-01-01T00:00:10Z"), parse_time("2026-01-01T00:00:20Z"))
    assert interval_relation(long_left, long_right, 1.0) == "OVERLAP_UNKNOWN", \
        "SIMULTANEOUS не выводится из близости границ длительных интервалов"
    assert interval_relation(left, right, None) == "UNKNOWN"


# --- Идентификаторы и диагностические классы -----------------------------------

def test_derived_evidence_id_depends_on_content_and_provenance_only():
    base = derived_evidence_id("cev", "network_context", 3.0, [{"ref_type": "feature_bundle", "id": "a"}])
    same = derived_evidence_id("cev", "network_context", 3.0, [{"ref_type": "feature_bundle", "id": "a"}])
    changed_value = derived_evidence_id("cev", "network_context", 4.0, [{"ref_type": "feature_bundle", "id": "a"}])
    changed_origin = derived_evidence_id("cev", "network_context", 3.0, [{"ref_type": "feature_bundle", "id": "b"}])
    assert base == same and base != changed_value and base != changed_origin
    with pytest.raises(ContractError):
        derived_evidence_id("corr", "network_context", 3.0, [])


def test_dependency_classes_are_diagnostic_and_keep_ambiguity_ambiguous():
    items = [
        {"evidence_id": "cev_1", "derived_from": [{"ref_type": "feature_bundle", "id": "a"}]},
        {"evidence_id": "cev_2", "derived_from": [{"ref_type": "feature_bundle", "id": "a"}]},
        {"evidence_id": "cev_3", "derived_from": [{"ref_type": "feature_bundle", "id": "b"}]},
    ]
    classes = dependency_classes(items)
    assert len(classes) == 2
    assert not any("independent" in str(row).lower() for row in classes), \
        "классы общности происхождения не называются статистической независимостью"


def test_correlation_result_v3_carries_embedded_policy_version():
    _, observations, _, graph, features, detections = _pipeline()
    result = correlate(observations, features, detections, graph, None)
    assert result["schema_version"] == "correlation_result_v3"
    assert result["semantic_policy_version"] == SEMANTIC_POLICY_VERSION
    assert "evidence_dependency_classes" in result and result["evidence_dependency_classes"]["diagnostic_only"] is True
