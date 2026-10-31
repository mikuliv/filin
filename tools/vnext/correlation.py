"""Инженерная многооконная корреляция, кандидаты инцидентов и ATT&CK vNext."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from itertools import combinations
from typing import Any

from .context import context_fact_state, ordering_status, resolve_entity_references, stream_fitness
from .contracts import ContractError, canonical_digest, validate_json_schema_instance
from .evidence import (
    SEMANTIC_POLICY_VERSION, dependency_classes, derived_evidence_id, extent_hull,
    interval_relation, observation_extent, parse_time, resolve_clock_guarantee,
    temporal_basis, to_iso, validate_evidence_graph,
)
from .detection import validate_detection_result
from .features import validate_feature_bundle
from .graph import validate_interaction_graph
from .telemetry import validate_observation_bundle, verify_digest, with_digest


FORBIDDEN_CORRELATION_KEYS = {"scenario_id", "scenario_variant", "generator_id", "generator_family", "expected_taxonomy_node", "sealed_ground_truth", "ground_truth", "ground_truth_ref", "realization_id", "realization_metadata", "attack_label", "label_id"}
HYPOTHESES = {"reconnaissance_progression", "credential_abuse_recurrence", "c2_like_persistence", "benign_monitoring", "possible_lateral_activity"}


def assert_correlation_leakage_free(value: Any) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in FORBIDDEN_CORRELATION_KEYS:
                raise ContractError(f"forbidden correlation input: {key}")
            assert_correlation_leakage_free(nested)
    elif isinstance(value, list):
        for nested in value: assert_correlation_leakage_free(nested)


def _groups(features: list[dict[str, Any]], group_id: str) -> list[dict[str, float]]:
    return [group["values"] for bundle in features for group in bundle["groups"] if group["group_id"] == group_id and group["status"] == "AVAILABLE"]


def _mean(rows: list[dict[str, float]], key: str) -> float:
    values = [float(row.get(key, 0)) for row in rows]
    return sum(values)/len(values) if values else 0.0


def _active_context(context: dict[str, Any] | None, fact_type: str, as_of: str) -> list[dict[str, Any]]:
    if not context: return []
    return [fact for fact in context["facts"] if fact["fact_type"] == fact_type and context_fact_state(fact, as_of, stale_after_seconds=86400) == "ACTIVE"]


def _feature_ref(bundle: dict[str, Any]) -> dict[str, Any]:
    return {"ref_type": "feature_bundle", "feature_bundle_id": bundle["feature_bundle_id"], "canonical_digest": bundle["canonical_digest"]}


def _context_ref(fact: dict[str, Any]) -> dict[str, Any]:
    return {"ref_type": "context_fact", "fact_id": fact["fact_id"], "canonical_digest": fact["canonical_digest"]}


def _edge_ref(edge: dict[str, Any], graph: dict[str, Any]) -> dict[str, Any]:
    return {"ref_type": "graph_edge", "edge_digest": canonical_digest(edge), "graph_id": graph["graph_id"]}


def _resolution_ref(resolution: dict[str, Any]) -> dict[str, Any]:
    return {"ref_type": "entity_resolution", "resolution_id": resolution["resolution_id"], "canonical_digest": resolution["canonical_digest"]}


def _windows_extent(observations: list[dict[str, Any]]) -> list[str] | None:
    return extent_hull([observation_extent(row) for row in observations])


def _evidence_item(kind: str, value: Any, derived_from: list[dict[str, Any]], observation_refs: list[str], time_extent: list[str] | None, *, prefix: str = "cev") -> dict[str, Any]:
    refs = sorted(set(observation_refs))
    return {"evidence_id": derived_evidence_id(prefix, kind, value, derived_from), "kind": kind, "value": value,
            "derived_from": derived_from, "observation_refs": refs, "time_extent": time_extent}


def _align_inputs(observations: list[dict[str, Any]], features: list[dict[str, Any]], detections: list[dict[str, Any]], graph: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Проверяет и канонически упорядочивает provenance-цепочку D7."""
    observation_by_id: dict[str, dict[str, Any]] = {}
    for observation in observations:
        validate_observation_bundle(observation)
        if observation["bundle_id"] in observation_by_id:
            raise ContractError("duplicate observation in correlation input")
        observation_by_id[observation["bundle_id"]] = observation

    feature_by_observation: dict[str, dict[str, Any]] = {}
    feature_by_id: dict[str, dict[str, Any]] = {}
    for bundle in features:
        validate_feature_bundle(bundle)
        ref = bundle["observation_ref"]
        observation = observation_by_id.get(ref.get("bundle_id"))
        if observation is None or ref.get("canonical_digest") != observation["canonical_digest"]:
            raise ContractError("feature bundle observation provenance mismatch")
        if ref["bundle_id"] in feature_by_observation or bundle["feature_bundle_id"] in feature_by_id:
            raise ContractError("duplicate feature bundle in correlation input")
        feature_by_observation[ref["bundle_id"]] = bundle
        feature_by_id[bundle["feature_bundle_id"]] = bundle

    detection_by_feature: dict[str, dict[str, Any]] = {}
    for detection in detections:
        validate_detection_result(detection)
        ref = detection["feature_bundle_ref"]
        bundle = feature_by_id.get(ref.get("feature_bundle_id"))
        if bundle is None or ref.get("canonical_digest") != bundle["canonical_digest"]:
            raise ContractError("detection result feature provenance mismatch")
        if ref["feature_bundle_id"] in detection_by_feature:
            raise ContractError("duplicate detection result in correlation input")
        detection_by_feature[ref["feature_bundle_id"]] = detection

    if set(feature_by_observation) != set(observation_by_id) or set(detection_by_feature) != set(feature_by_id):
        raise ContractError("correlation provenance chain is incomplete")
    if set(graph["source_observations"]) != set(observation_by_id):
        raise ContractError("interaction graph observation provenance mismatch")
    graph_observations = {node["node_id"]: node for node in graph["nodes"] if node["node_type"] == "observation"}
    for bundle_id, observation in observation_by_id.items():
        node = graph_observations.get(bundle_id)
        if node is None or node.get("canonical_ref") != observation["canonical_digest"]:
            raise ContractError("interaction graph observation digest mismatch")

    ordered_observations = sorted(observations, key=lambda row: row["bundle_id"])
    ordered_features = [feature_by_observation[row["bundle_id"]] for row in ordered_observations]
    ordered_detections = [detection_by_feature[row["feature_bundle_id"]] for row in ordered_features]
    return ordered_observations, ordered_features, ordered_detections


def validate_correlation_result(
    value: dict[str, Any], *, observations: list[dict[str, Any]] | None = None,
    features: list[dict[str, Any]] | None = None,
    detections: list[dict[str, Any]] | None = None,
    graph: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Контрактная и содержательная проверка correlation_result_v3."""
    version = value.get("schema_version")
    if version not in {"correlation_result_v2", "correlation_result_v3"}:
        raise ContractError("unsupported correlation result version")
    validate_json_schema_instance(f"{version}.schema.json", value)
    verify_digest(value)
    resolutions = value.get("identity_resolutions", [])
    resolution_ids: set[str] = set()
    for resolution in resolutions:
        validate_json_schema_instance("entity_resolution_v1.schema.json", resolution)
        verify_digest(resolution)
        if resolution["resolution_id"] in resolution_ids:
            raise ContractError("duplicate identity resolution")
        resolution_ids.add(resolution["resolution_id"])
    resolution_refs = {(row["resolution_id"], row["canonical_digest"]): row for row in resolutions}
    evidence = value["supporting_evidence"] + value["contradictory_evidence"]
    validate_evidence_graph(evidence)
    evidence_ids = {row["evidence_id"] for row in evidence}
    if any(set(row["evidence_refs"]) - evidence_ids for row in value["hypotheses"]):
        raise ContractError("hypothesis references unknown correlation evidence")
    evidence_by_id = {row["evidence_id"]: row for row in evidence}
    for item in evidence:
        for ref in item["derived_from"]:
            if ref.get("ref_type") != "entity_resolution":
                continue
            resolution = resolution_refs.get((ref.get("resolution_id"), ref.get("canonical_digest")))
            if resolution is None:
                raise ContractError("unresolved identity resolution provenance reference")
            if resolution["state"] not in {"EXACT", "STRONG"}:
                raise ContractError("unresolved identity cannot support correlation evidence")
    for hypothesis in value["hypotheses"]:
        if version != "correlation_result_v3" or hypothesis["hypothesis_id"] != "possible_lateral_activity":
            continue
        lateral_evidence = [evidence_by_id[ref] for ref in hypothesis["evidence_refs"]]
        if not lateral_evidence or any(
            not any(ref.get("ref_type") == "entity_resolution" for ref in item["derived_from"])
            for item in lateral_evidence
        ):
            raise ContractError("possible lateral activity requires identity resolution provenance")
    linked_observation_ids = {row["bundle_id"] for row in value["linked_observations"]}
    if any(set(row["observation_refs"]) - linked_observation_ids for row in evidence):
        raise ContractError("evidence references unknown observation")
    start, end = parse_time(value["time_range"]["start"]), parse_time(value["time_range"]["end"])
    if start > end:
        raise ContractError("correlation time range is reversed")
    for item in evidence:
        extent = item.get("time_extent")
        if extent is not None and (len(extent) != 2 or parse_time(extent[0]) > parse_time(extent[1])):
            raise ContractError("evidence time extent is invalid")
        prefix = item["evidence_id"].split("_", 1)[0]
        if derived_evidence_id(prefix, item["kind"], item["value"], item["derived_from"]) != item["evidence_id"]:
            raise ContractError("derived evidence identifier does not match provenance")

    if observations is not None and features is not None and detections is not None and graph is not None:
        aligned_observations, aligned_features, aligned_detections = _align_inputs(observations, features, detections, graph)
        expected_observations = [{"bundle_id": row["bundle_id"], "canonical_digest": row["canonical_digest"]} for row in aligned_observations]
        expected_features = [{"feature_bundle_id": row["feature_bundle_id"], "canonical_digest": row["canonical_digest"]} for row in aligned_features]
        expected_detections = [{"result_id": row["result_id"], "canonical_digest": row["canonical_digest"]} for row in aligned_detections]
        if value["linked_observations"] != expected_observations or value["linked_feature_bundles"] != expected_features or value["linked_detection_results"] != expected_detections:
            raise ContractError("correlation linked input provenance mismatch")
        if value["graph_ref"] != {"graph_id": graph["graph_id"], "canonical_digest": graph["canonical_digest"]}:
            raise ContractError("correlation graph provenance mismatch")
        expected_context = {"profile_id": context["profile_id"], "canonical_digest": context["canonical_digest"]} if context else None
        if value["context_ref"] != expected_context:
            raise ContractError("correlation context provenance mismatch")

        feature_refs = {(row["feature_bundle_id"], row["canonical_digest"]): row for row in aligned_features}
        edge_refs = {(canonical_digest(row), graph["graph_id"]): row for row in graph["edges"]}
        context_refs = {(row["fact_id"], row["canonical_digest"]) for row in context["facts"]} if context else set()
        edges_by_digest = {canonical_digest(row): row for row in graph["edges"]}
        graph_nodes = {row["node_id"]: row for row in graph["nodes"]}
        for resolution in resolutions:
            resolved_edges = [edges_by_digest.get(ref) for ref in resolution["provenance_refs"]]
            if any(edge is None for edge in resolved_edges):
                raise ContractError("identity resolution references unknown graph provenance")
            auth_edges = [edge for edge in resolved_edges if edge and edge["edge_type"] == "AUTHENTICATED_TO"]
            service_edges = [edge for edge in resolved_edges if edge and edge["edge_type"] == "ACCESSED_SERVICE"]
            if len(resolved_edges) != 2 or len(auth_edges) != 1 or len(service_edges) != 1:
                raise ContractError("identity resolution requires one auth and one service graph edge")
            auth_edge, service_edge = auth_edges[0], service_edges[0]
            auth_target, service_target = graph_nodes[auth_edge["target"]], graph_nodes[service_edge["target"]]
            expected_resolution = resolve_entity_references(
                auth_edge["target"], service_edge["target"],
                left_type=auth_target.get("entity_type") or "unknown",
                right_type=service_target.get("entity_type") or "unknown",
                left_namespace=auth_target.get("identity_scope", "unknown"),
                right_namespace=service_target.get("identity_scope", "unknown"),
                provenance_refs=resolution["provenance_refs"],
            )
            if resolution != expected_resolution:
                raise ContractError("identity resolution does not match graph provenance")
        for item in evidence:
            expected_observations: set[str] = set()
            item_edge_digests: set[str] = set()
            item_resolutions: list[dict[str, Any]] = []
            for ref in item["derived_from"]:
                ref_type = ref["ref_type"]
                if ref_type == "feature_bundle":
                    bundle = feature_refs.get((ref.get("feature_bundle_id"), ref.get("canonical_digest")))
                    if bundle is None:
                        raise ContractError("unresolved feature provenance reference")
                    expected_observations.add(bundle["observation_ref"]["bundle_id"])
                if ref_type == "graph_edge":
                    edge = edge_refs.get((ref.get("edge_digest"), ref.get("graph_id")))
                    if edge is None:
                        raise ContractError("unresolved graph provenance reference")
                    expected_observations.update(edge["observation_ids"])
                    item_edge_digests.add(ref["edge_digest"])
                if ref_type == "context_fact" and (ref.get("fact_id"), ref.get("canonical_digest")) not in context_refs:
                    raise ContractError("unresolved context provenance reference")
                if ref_type == "entity_resolution":
                    resolution = resolution_refs.get((ref.get("resolution_id"), ref.get("canonical_digest")))
                    if resolution is None:
                        raise ContractError("unresolved identity resolution provenance reference")
                    if resolution["state"] not in {"EXACT", "STRONG"}:
                        raise ContractError("unresolved identity cannot support correlation evidence")
                    item_resolutions.append(resolution)
                if ref_type not in {"feature_bundle", "graph_edge", "context_fact", "correlation_evidence", "entity_resolution"}:
                    raise ContractError("unsupported correlation evidence provenance type")
            if set(item["observation_refs"]) != expected_observations:
                raise ContractError("evidence observation provenance mismatch")
            if item_resolutions:
                resolution_edges = set().union(*(set(row["provenance_refs"]) for row in item_resolutions))
                if resolution_edges != item_edge_digests:
                    raise ContractError("identity resolution and evidence graph edges differ")

        observation_map = {row["bundle_id"]: row for row in aligned_observations}
        epsilon = value["temporal_policy"]["clock_epsilon_seconds"]
        domain = value["temporal_policy"]["ordering_domain"]
        for relation in value["temporal_relations"]:
            left, right = observation_map.get(relation["left"]), observation_map.get(relation["right"])
            if left is None or right is None or epsilon is None or domain is None:
                raise ContractError("temporal relation has unresolved ordering provenance")
            if set(relation["basis"].get("source_refs", [])) != {left["bundle_id"], right["bundle_id"]}:
                raise ContractError("temporal relation source basis mismatch")
            if relation["basis"].get("ordering_domain") != domain or relation["basis"].get("epsilon_seconds") != epsilon:
                raise ContractError("temporal relation clock basis mismatch")
            if interval_relation(observation_extent(left), observation_extent(right), epsilon) != "PRECEDES":
                raise ContractError("temporal relation is not supported by observation extents")
    assert_correlation_leakage_free(value)
    return value


def correlate(observations: list[dict[str, Any]], features: list[dict[str, Any]], detections: list[dict[str, Any]], graph: dict[str, Any], context: dict[str, Any] | None, *, allowed_lateness_seconds: float = 10, watermark: str | None = None, clock_epsilon_seconds: float | None = None, clock_guarantees: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    if not (len(observations) == len(features) == len(detections)) or len(observations) < 2:
        raise ContractError("correlation requires aligned multiple windows")
    assert_correlation_leakage_free([observations, features, detections, graph, context]); validate_interaction_graph(graph)
    observations, features, detections = _align_inputs(observations, features, detections, graph)
    if context is not None:
        verify_digest(context)
    effective_epsilon, ordering_domain = resolve_clock_guarantee(observations, clock_guarantees, clock_epsilon_seconds)
    network = _groups(features, "network_context_v1"); temporal = _groups(features, "temporal_v1"); auth = _groups(features, "authentication_v1"); http = _groups(features, "http_behavior_v1"); graph_groups = _groups(features, "interaction_graph_v1")
    network_bundles = [bundle for bundle in features for group in bundle["groups"] if group["group_id"] == "network_context_v1" and group["status"] == "AVAILABLE"]
    auth_bundles = [bundle for bundle in features for group in bundle["groups"] if group["group_id"] == "authentication_v1" and group["status"] == "AVAILABLE"]
    bundle_observation = {bundle["feature_bundle_id"]: observation["bundle_id"] for bundle, observation in zip(features, observations)}
    evidence: list[dict[str, Any]] = []; contradictions: list[dict[str, Any]] = []; scored: dict[str, float] = defaultdict(float)
    evidence_for: dict[str, list[str]] = defaultdict(list); unknowns: list[dict[str, Any]] = []
    network_refs = [_feature_ref(bundle) for bundle in network_bundles]
    network_obs = [bundle_observation[bundle["feature_bundle_id"]] for bundle in network_bundles]
    network_obs_rows = [observation for observation, bundle in zip(observations, features) if bundle in network_bundles]
    recurrence = _mean(network, "cross_window_recurrence"); port_fanout = max((row.get("port_fan_out", 0) for row in network), default=0); endpoint_stability = _mean(network, "endpoint_stability")
    if port_fanout > 1:
        scored["reconnaissance_progression"] += min(0.55, port_fanout/10)
        item = _evidence_item("network_context", port_fanout, network_refs, network_obs, _windows_extent(network_obs_rows))
        evidence.append(item); evidence_for["reconnaissance_progression"].append(item["evidence_id"])
    if recurrence > 0:
        scored["reconnaissance_progression"] += 0.35*recurrence
        item = _evidence_item("historical_recurrence", recurrence, network_refs, network_obs, _windows_extent(network_obs_rows))
        evidence.append(item); evidence_for["reconnaissance_progression"].append(item["evidence_id"])
    failures = sum(row.get("failure_count", 0) for row in auth); accounts = max((row.get("unique_accounts", 0) for row in auth), default=0)
    if failures:
        scored["credential_abuse_recurrence"] = min(0.8, failures/8 + accounts/8)
        auth_refs = [_feature_ref(bundle) for bundle in auth_bundles]
        auth_obs = [bundle_observation[bundle["feature_bundle_id"]] for bundle in auth_bundles]
        auth_obs_rows = [observation for observation, bundle in zip(observations, features) if bundle in auth_bundles]
        item = _evidence_item("feature", failures, auth_refs, auth_obs, _windows_extent(auth_obs_rows))
        evidence.append(item); evidence_for["credential_abuse_recurrence"].append(item["evidence_id"])
    periodicity = _mean(temporal, "periodicity_score"); path_repeat = _mean(http, "repeated_path_ratio")
    if recurrence > 0 and endpoint_stability > 0:
        scored["c2_like_persistence"] = min(0.85, 0.3*recurrence + 0.25*endpoint_stability + 0.2*periodicity + 0.15*path_repeat)
        item = _evidence_item("entity_relationship", endpoint_stability, network_refs, network_obs, _windows_extent(network_obs_rows))
        evidence.append(item); evidence_for["c2_like_persistence"].append(item["evidence_id"])
    start = to_iso(min(observation_extent(row)[0] for row in observations))
    end = to_iso(max(observation_extent(row)[1] for row in observations))
    approved = _active_context(context, "approved_scanner_role", end); monitoring = _active_context(context, "monitoring_system_role", end); expected = _active_context(context, "expected_communication_relationship", end); maintenance = _active_context(context, "maintenance_window", end)
    new_targets = float(network[-1].get("new_target_ratio", 0)) if network else 0.0
    overlap = float(network[-1].get("historical_target_overlap", 0)) if network else 0.0
    context_drift = False
    if approved or monitoring:
        role_support = 0.25
        if expected: role_support += 0.25
        if recurrence > 0: role_support += 0.25*recurrence
        if maintenance: role_support += 0.1
        scored["benign_monitoring"] = role_support
        role_facts = approved + monitoring + expected + maintenance
        role_refs = [_context_ref(fact) for fact in role_facts]
        role_extent = extent_hull([(parse_time(fact["first_seen"]), parse_time(fact["last_seen"])) for fact in role_facts])
        item = _evidence_item("context_fact", "active_declared_role", role_refs, [], role_extent)
        evidence.append(item); evidence_for["benign_monitoring"].append(item["evidence_id"])
        if new_targets > overlap or port_fanout > max(2.0, _mean(network[:-1], "port_fan_out") * 1.5 if len(network)>1 else 2.0):
            context_drift = True
            drift_value = {"new_target_ratio": new_targets, "historical_overlap": overlap, "port_fan_out": port_fanout}
            drift_refs = role_refs + ([_feature_ref(network_bundles[-1])] if network_bundles else [])
            drift_obs = [bundle_observation[network_bundles[-1]["feature_bundle_id"]]] if network_bundles else []
            item = _evidence_item("context_poisoning_guard", drift_value, drift_refs, drift_obs, _windows_extent(network_obs_rows[-1:]) if network_obs_rows else role_extent, prefix="ccx")
            contradictions.append(item)
            # Сохраняем числовую семантику до A′: подтверждённый drift
            # уменьшает доверие к benign_monitoring, не меняя provenance.
            scored["benign_monitoring"] *= 0.35
        else:
            if approved and "reconnaissance_progression" in scored: scored["reconnaissance_progression"] *= 0.45
            if monitoring and expected and "c2_like_persistence" in scored: scored["c2_like_persistence"] *= 0.65
    auth_edges = [row for row in graph["edges"] if row["edge_type"] == "AUTHENTICATED_TO"]
    service_edges = [row for row in graph["edges"] if row["edge_type"] == "ACCESSED_SERVICE"]
    graph_nodes = {row["node_id"]: row for row in graph["nodes"]}
    identity_resolutions_by_id: dict[str, dict[str, Any]] = {}
    qualified: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for auth_edge in auth_edges:
        for service_edge in service_edges:
            auth_target = graph_nodes[auth_edge["target"]]
            service_target = graph_nodes[service_edge["target"]]
            resolution = resolve_entity_references(
                auth_edge["target"], service_edge["target"],
                left_type=auth_target.get("entity_type") or "unknown",
                right_type=service_target.get("entity_type") or "unknown",
                left_namespace=auth_target.get("identity_scope", "unknown"),
                right_namespace=service_target.get("identity_scope", "unknown"),
                provenance_refs=[canonical_digest(auth_edge), canonical_digest(service_edge)],
            )
            identity_resolutions_by_id[resolution["resolution_id"]] = resolution
            if resolution["state"] in {"EXACT", "STRONG"}:
                qualified.append((auth_edge, service_edge, resolution))
    identity_resolutions = sorted(identity_resolutions_by_id.values(), key=lambda row: row["resolution_id"])
    if auth_edges and service_edges and not qualified:
        unknowns.append({"kind": "lateral_identity_unresolved", "limitation": "cross-protocol service identity unresolved",
                         "auth_edge_count": len(auth_edges), "service_edge_count": len(service_edges)})
    proven_pairs = []
    for auth_edge, service_edge, resolution in qualified:
        relation = interval_relation((parse_time(auth_edge["first_seen"]), parse_time(auth_edge["last_seen"])),
                                     (parse_time(service_edge["first_seen"]), parse_time(service_edge["last_seen"])),
                                     effective_epsilon)
        if relation == "PRECEDES":
            proven_pairs.append((auth_edge, service_edge, resolution))
    if qualified and not proven_pairs:
        unknowns.append({"kind": "lateral_temporal_order_unproven", "qualified_pair_count": len(qualified)})
    if proven_pairs:
        unique_auth = {canonical_digest(a) for a, _, _ in proven_pairs}; unique_service = {canonical_digest(s) for _, s, _ in proven_pairs}
        scored["possible_lateral_activity"] = min(0.8, 0.35 + 0.1*len(unique_auth) + 0.05*len(unique_service))
        edge_refs = [_edge_ref(edge, graph) for auth_edge, service_edge, _ in proven_pairs for edge in (auth_edge, service_edge)]
        resolution_refs = [_resolution_ref(resolution) for _, _, resolution in proven_pairs]
        edge_extent = extent_hull([(parse_time(edge["first_seen"]), parse_time(edge["last_seen"])) for auth_edge, service_edge, _ in proven_pairs for edge in (auth_edge, service_edge)])
        lateral_obs = sorted({ref for auth_edge, service_edge, _ in proven_pairs for edge in (auth_edge, service_edge) for ref in edge["observation_ids"]})
        item = _evidence_item("temporal_relation", True, edge_refs + resolution_refs, lateral_obs, edge_extent)
        evidence.append(item); evidence_for["possible_lateral_activity"].append(item["evidence_id"])
    ranked = sorted(scored.items(), key=lambda row: (-row[1], row[0])); top = ranked[0][1] if ranked else 0.0; margin = top-(ranked[1][1] if len(ranked)>1 else 0.0)
    reasons = []
    if top < 0.6: reasons.append("insufficient_support")
    if len(ranked)>1 and margin < 0.12: reasons.append("ambiguous_hypotheses")
    if contradictions and ranked and ranked[0][0] == "benign_monitoring": reasons.append("context_drift")
    hypotheses = [{"hypothesis_id": name, "support_score": score, "evidence_refs": evidence_for.get(name, []), "alternative": index>0} for index,(name,score) in enumerate(ranked)]
    temporal_relations: list[dict[str, Any]] = []
    for left, right in combinations(observations, 2):
        relation = interval_relation(observation_extent(left), observation_extent(right), effective_epsilon)
        if relation in {"PRECEDES", "PRECEDES_REVERSED"}:
            proven_left, proven_right = (left, right) if relation == "PRECEDES" else (right, left)
            basis = temporal_basis(observation_extent(proven_left), observation_extent(proven_right), effective_epsilon,
                                   [left["bundle_id"], right["bundle_id"]], domain=ordering_domain)
            temporal_relations.append({"relation": "PRECEDES", "left": proven_left["bundle_id"], "right": proven_right["bundle_id"], "basis": basis})
        else:
            unknowns.append({"kind": "observation_order_unproven", "left": left["bundle_id"], "right": right["bundle_id"], "relation": relation})
    stream_assessment = [{"bundle_id": row["bundle_id"],
                          "stream_fitness": stream_fitness(row["temporal_summary"]["event_time"], row["temporal_summary"]["ingest_time"], watermark, allowed_lateness_seconds),
                          "offline_eligible": bool(row["temporal_summary"]["event_time"] and row["temporal_summary"]["ingest_time"])} for row in observations]
    entities = sorted({node["node_id"] for node in graph["nodes"] if node["node_type"] == "entity"})
    validate_evidence_graph(evidence + contradictions)
    base = {"schema_version":"correlation_result_v3","linked_observations":[{"bundle_id":row["bundle_id"],"canonical_digest":row["canonical_digest"]} for row in observations],"linked_feature_bundles":[{"feature_bundle_id":row["feature_bundle_id"],"canonical_digest":row["canonical_digest"]} for row in features],"linked_detection_results":[{"result_id":row["result_id"],"canonical_digest":row["canonical_digest"]} for row in detections],"graph_ref":{"graph_id":graph["graph_id"],"canonical_digest":graph["canonical_digest"]},"context_ref":{"profile_id":context["profile_id"],"canonical_digest":context["canonical_digest"]} if context else None,"identity_resolutions":identity_resolutions,"involved_entities":entities,"time_range":{"start":start,"end":end},"hypotheses":hypotheses,"supporting_evidence":evidence,"contradictory_evidence":contradictions,"temporal_relations":sorted(temporal_relations,key=lambda row:(row["left"],row["right"])),"unknowns":sorted(unknowns,key=canonical_digest),"support_score":top,"abstention":{"abstained":bool(reasons),"reasons":reasons,"final_state":"UNKNOWN" if reasons else "CONTEXTUAL_HYPOTHESIS"},"maturity":"implemented","temporal_policy":{"clock_epsilon_seconds":effective_epsilon,"ordering_domain":ordering_domain,"watermark":watermark,"allowed_lateness_seconds":allowed_lateness_seconds},"stream_assessment":stream_assessment,"evidence_dependency_classes":{"diagnostic_only":True,"classes":dependency_classes(evidence)},"semantic_policy_version":SEMANTIC_POLICY_VERSION}
    result = with_digest(base,id_field="correlation_id",id_prefix="correlation")
    return validate_correlation_result(result, observations=observations, features=features, detections=detections, graph=graph, context=context)


ATTACK_SUBSET = {
    "reconnaissance_progression": [("T1046","Network Service Discovery"),("T1018","Remote System Discovery")],
    "credential_abuse_recurrence": [("T1110","Brute Force"),("T1110.003","Password Spraying")],
    "c2_like_persistence": [("T1071.001","Web Protocols"),("T1105","Ingress Tool Transfer")],
    "possible_lateral_activity": [("T1021","Remote Services"),("T1078","Valid Accounts")],
}


def map_attack_evidence(correlation: dict[str, Any]) -> dict[str, Any]:
    assert_correlation_leakage_free(correlation)
    candidates=[]
    for hypothesis in correlation["hypotheses"]:
        for technique_id, name in ATTACK_SUBSET.get(hypothesis["hypothesis_id"], []):
            candidates.append({"technique_id":technique_id,"technique_name":name,"attack_reference":"https://attack.mitre.org/techniques/"+technique_id.replace(".","/"),"mapping_source":"manually_curated_engineering_subset_v1","supporting_evidence":hypothesis["evidence_refs"],"contradictory_evidence":[row["evidence_id"] for row in correlation["contradictory_evidence"]],"support_score":hypothesis["support_score"]})
    base={"schema_version":"attack_evidence_mapping_v1","mapping_id":"attack_map_"+canonical_digest(candidates),"knowledge_base":{"name":"MITRE ATT&CK","subset_version":"filin-engineering-v1","corpus_downloaded":False},"candidates":sorted(candidates,key=lambda row:(-row["support_score"],row["technique_id"]))}
    result=with_digest(base); validate_json_schema_instance("attack_evidence_mapping_v1.schema.json",result); verify_digest(result); return result


def build_attack_chain(correlation: dict[str, Any]) -> dict[str, Any]:
    if correlation.get("schema_version") not in {"correlation_result_v2", "correlation_result_v3"}:
        raise ContractError("attack chain requires correlation_result_v2 or correlation_result_v3")
    ordered_names=[name for name in ("reconnaissance_progression","credential_abuse_recurrence","possible_lateral_activity","c2_like_persistence") if any(row["hypothesis_id"]==name for row in correlation["hypotheses"])]
    evidence_by_id={row["evidence_id"]:row for row in correlation["supporting_evidence"]}
    epsilon=correlation["temporal_policy"]["clock_epsilon_seconds"]
    stages=[]; unknowns=[]
    for index,name in enumerate(ordered_names):
        hypothesis=next(row for row in correlation["hypotheses"] if row["hypothesis_id"]==name)
        extents=[evidence_by_id[ref]["time_extent"] for ref in hypothesis["evidence_refs"] if ref in evidence_by_id and evidence_by_id[ref]["time_extent"]]
        if extents:
            start=min(parse_time(row[0]) for row in extents); end=max(parse_time(row[1]) for row in extents)
            extent=[to_iso(start),to_iso(end)]
        else:
            extent=None; unknowns.append({"stage_index":index,"kind":"ordering_unproven","behavior_hypothesis":name})
        stages.append({"stage_index":index,"behavior_hypothesis":name,"linked_entities":correlation["involved_entities"],"evidence":hypothesis["evidence_refs"],"temporal_extent":extent,"support_score":hypothesis["support_score"]})
    # D3: доказанные временные отношения вычисляются по T1/T2 из экстентов стадий;
    # шаблонный порядок — только гипотеза, не факт наблюдения.
    temporal_links=[]
    for left,right in zip(stages,stages[1:]):
        link={"left_stage":left["stage_index"],"right_stage":right["stage_index"]}
        if left["temporal_extent"] and right["temporal_extent"] and epsilon is not None:
            relation=interval_relation((parse_time(left["temporal_extent"][0]),parse_time(left["temporal_extent"][1])),(parse_time(right["temporal_extent"][0]),parse_time(right["temporal_extent"][1])),epsilon)
            if relation in {"PRECEDES","PRECEDES_REVERSED"}:
                proven_left,proven_right=(left,right) if relation=="PRECEDES" else (right,left)
                basis=temporal_basis((parse_time(proven_left["temporal_extent"][0]),parse_time(proven_left["temporal_extent"][1])),(parse_time(proven_right["temporal_extent"][0]),parse_time(proven_right["temporal_extent"][1])),epsilon,[row["behavior_hypothesis"] for row in (proven_left,proven_right)])
                temporal_links.append({**link,"relation":"PRECEDES","left_stage":proven_left["stage_index"],"right_stage":proven_right["stage_index"],"basis":basis})
            else:
                temporal_links.append({**link,"relation":relation})
        else:
            temporal_links.append({**link,"relation":"UNKNOWN"})
    template_order={"order":["reconnaissance_progression","credential_abuse_recurrence","possible_lateral_activity","c2_like_persistence"],"basis":"canonical_template","hypothesis_only":True}
    base={"schema_version":"attack_chain_hypothesis_v2","stages":stages,"temporal_links":temporal_links,"template_order":template_order,"unknowns":unknowns,"alternatives":[row["hypothesis_id"] for row in correlation["hypotheses"] if row["hypothesis_id"] not in ordered_names],"support_score":correlation["support_score"],"status":"hypothesis","semantic_policy_version":SEMANTIC_POLICY_VERSION}
    result=with_digest(base,id_field="chain_id",id_prefix="chain"); validate_json_schema_instance("attack_chain_hypothesis_v2.schema.json",result); verify_digest(result); return result


def build_incident_candidate(correlation: dict[str, Any], attack_mapping: dict[str, Any], chain: dict[str, Any]) -> dict[str, Any]:
    assert_correlation_leakage_free([correlation,attack_mapping,chain])
    top=correlation["hypotheses"][0]["hypothesis_id"] if correlation["hypotheses"] else None
    status="NEEDS_MORE_EVIDENCE" if correlation["abstention"]["abstained"] else ("LIKELY_BENIGN" if top=="benign_monitoring" else "SUSPICIOUS")
    base={"schema_version":"incident_candidate_v1","time_range":correlation["time_range"],"entities":correlation["involved_entities"],"observations":[row["bundle_id"] for row in correlation["linked_observations"]],"detection_results":[row["result_id"] for row in correlation["linked_detection_results"]],"correlation_results":[correlation["correlation_id"]],"hypotheses":[chain["chain_id"]]+[row["hypothesis_id"] for row in correlation["hypotheses"]],"evidence":[row["evidence_id"] for row in correlation["supporting_evidence"]],"contradictions":[row["evidence_id"] for row in correlation["contradictory_evidence"]],"attack_candidates":[row["technique_id"] for row in attack_mapping["candidates"]],"support_score":correlation["support_score"],"status":status}
    result=with_digest(base,id_field="candidate_id",id_prefix="incident"); validate_json_schema_instance("incident_candidate_v1.schema.json",result); verify_digest(result); assert_correlation_leakage_free(result); return result


def build_correlation_registry() -> dict[str, Any]:
    specs=[("reconnaissance_progression_v1",["network_context_v1"],["network.flow"],["CONNECTED_TO","ACCESSED_SERVICE"],["approved_scanner_role","maintenance_window"]),("credential_abuse_recurrence_v1",["authentication_v1","interaction_graph_v1"],["auth.attempt"],["AUTHENTICATED_TO"],[]),("c2_like_persistence_v1",["temporal_v1","network_context_v1"],["network.flow","http.request"],["CONNECTED_TO","REQUESTED"],["expected_communication_relationship"]),("benign_monitoring_context_v1",["network_context_v1","temporal_v1"],["network.flow"],["CONNECTED_TO"],["monitoring_system_role"]),("possible_lateral_activity_v1",["authentication_v1","interaction_graph_v1"],["auth.attempt","network.flow"],["AUTHENTICATED_TO","ACCESSED_SERVICE"],[])]
    rows=[{"capability_id":cid,"version":"1.0.0","required_features":features,"required_telemetry":telemetry,"required_graph_edges":edges,"optional_context":context,"supported_behavior_families":[cid.rsplit("_v1",1)[0]],"maturity":"implemented","explanation_capability":True} for cid,features,telemetry,edges,context in specs]
    return with_digest({"schema_version":"correlation_registry_v1","registry_id":"filin_vnext_correlation_wave1","capabilities":rows})
