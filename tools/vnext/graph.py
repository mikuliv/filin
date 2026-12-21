"""Версионированный временной граф взаимодействий Filin vNext."""
from __future__ import annotations

import math
from copy import deepcopy
from graphlib import TopologicalSorter, CycleError
from collections import Counter, defaultdict
from itertools import combinations
from typing import Any

from .contracts import ContractError, canonical_digest, validate_json_schema_instance
from .evidence import CaptureOrder, ClockBound, capture_basis, validate_barrier, SEMANTIC_POLICY_VERSION, interval_relation, observation_extent, parse_time, resolve_clock_guarantee, temporal_basis, to_iso
from .telemetry import assert_no_ground_truth_leakage, validate_observation_bundle, verify_digest, with_digest


NODE_TYPES = {"entity", "observation", "detection_result", "correlation_result", "incident_candidate"}
EDGE_TYPES = {"CONNECTED_TO", "AUTHENTICATED_TO", "REQUESTED", "QUERIED", "ACCESSED_SERVICE", "OBSERVED_IN", "PRECEDES", "SUPPORTED_BY", "CONTRADICTS", "ASSOCIATED_WITH"}
GRAPH_FEATURES = ("out_degree", "in_degree", "weighted_degree", "unique_neighbor_count", "edge_type_distribution", "repeated_edge_ratio", "new_neighbor_ratio", "degree_change", "local_density", "temporal_edge_recurrence", "service_concentration", "account_host_fan_out", "host_account_fan_in")


def _ephemeral_entity_id(kind: str, value: str) -> str:
    """Создаёт локальную проекцию графа, а не каноническую сущность."""
    return "eph_" + canonical_digest({"kind": kind, "value": value})


def _entity_node(node_id: str, entity_type: str, identity_scope: str) -> dict[str, Any]:
    return {"node_id": node_id, "node_type": "entity", "entity_type": entity_type, "canonical_ref": None, "identity_scope": identity_scope}


def _add_edge(edges: dict[tuple[str, str, str, str], dict[str, Any]], source: str, target: str, edge_type: str, timestamp: str, observation_id: str, direction: str = "directed", basis: dict[str, Any] | None = None) -> None:
    if edge_type not in EDGE_TYPES:
        raise ContractError("unsupported graph edge type")
    key = (source, target, edge_type, direction)
    moment = to_iso(parse_time(timestamp))
    if key not in edges:
        edges[key] = {"source": source, "target": target, "edge_type": edge_type, "first_seen": moment, "last_seen": moment, "count": 0, "observation_ids": [], "direction": direction}
    edge = edges[key]; edge["count"] += 1
    edge["first_seen"] = to_iso(min(parse_time(edge["first_seen"]), parse_time(moment)))
    edge["last_seen"] = to_iso(max(parse_time(edge["last_seen"]), parse_time(moment)))
    edge["observation_ids"] = sorted(set(edge["observation_ids"] + [observation_id]))
    if basis is not None:
        edge["basis"] = basis


def _observation_order(left: dict[str, Any], right: dict[str, Any], epsilon_seconds: float | None, domain: str | None) -> tuple[str, dict[str, Any] | None]:
    """Отношение окон наблюдений по T1/T2 из нормализованных моментов времени.

    Порядок утверждается только при объявленном epsilon; позиция во входном
    списке основанием не является (T3). Возвращает (relation, basis|None).
    """
    left_extent, right_extent = observation_extent(left), observation_extent(right)
    relation = interval_relation(left_extent, right_extent, epsilon_seconds)
    if relation in {"PRECEDES", "PRECEDES_REVERSED"}:
        if relation == "PRECEDES_REVERSED":
            left_extent, right_extent = right_extent, left_extent
        basis = temporal_basis(left_extent, right_extent, epsilon_seconds,
                               [left["bundle_id"], right["bundle_id"]], domain=domain)
        return relation, basis
    return relation, None


def _graph_epsilon(observations: list[dict[str, Any]], clock_guarantees: dict[str, ClockBound] | None, clock_epsilon_seconds: float | None) -> tuple[float | None, str | None]:
    """Точность подтверждённого общего event-time домена окон."""
    return resolve_clock_guarantee(observations, clock_guarantees, clock_epsilon_seconds)


def build_interaction_graph(observations: list[dict[str, Any]], event_windows: list[list[dict[str, Any]]], detections: list[dict[str, Any]] | None = None, *, capture_order: CaptureOrder | None = None, docker_evidence_refs: list[dict[str, Any]] | None = None, clock_guarantees: dict[str, ClockBound] | None = None, clock_epsilon_seconds: float | None = None) -> dict[str, Any]:
    if len(observations) != len(event_windows) or not observations:
        raise ContractError("graph requires aligned observation and event windows")
    if len({row["bundle_id"] for row in observations}) != len(observations):
        raise ContractError("graph requires unique observations")
    assert_no_ground_truth_leakage(observations); assert_no_ground_truth_leakage(event_windows)
    epsilon, domain = _graph_epsilon(observations, clock_guarantees, clock_epsilon_seconds)
    barrier = capture_basis(capture_order, observations, epsilon)
    nodes: dict[str, dict[str, Any]] = {}; edges: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    unknown_temporal_pairs: list[dict[str, Any]] = []
    aligned = sorted(zip(observations, event_windows), key=lambda row: row[0]["bundle_id"])
    for observation, events in aligned:
        if not events:
            raise ContractError("graph requires observation events")
        validate_observation_bundle(observation, events=events)
        oid = observation["bundle_id"]
        nodes[oid] = {"node_id": oid, "node_type": "observation", "entity_type": None, "canonical_ref": observation["canonical_digest"], "identity_scope": "artifact"}
        for event in events:
            timestamp = event["temporal"]["event_timestamp"]
            for ref in event["entity_refs"]:
                nodes.setdefault(ref["entity_id"], _entity_node(ref["entity_id"], ref["entity_type"], "external_entity_reference"))
                _add_edge(edges, ref["entity_id"], oid, "OBSERVED_IN", timestamp, oid)
            refs = {ref["role"]: ref["entity_id"] for ref in event["entity_refs"]}
            source, destination = refs.get("source"), refs.get("destination")
            if event["event_type"] == "network.flow" and source and destination:
                _add_edge(edges, source, destination, "CONNECTED_TO", timestamp, oid)
                service = refs.get("target") or _ephemeral_entity_id("service", f"{destination}:{event['payload']['destination'].get('port', 0)}")
                scope = "external_entity_reference" if refs.get("target") else "ephemeral_graph_projection"
                nodes.setdefault(service, _entity_node(service, "service", scope))
                _add_edge(edges, source, service, "ACCESSED_SERVICE", timestamp, oid)
            elif event["event_type"] == "http.request" and source:
                url = _ephemeral_entity_id("url", f"{event['payload'].get('host','')}{event['payload'].get('path','')}")
                nodes.setdefault(url, _entity_node(url, "url", "ephemeral_graph_projection"))
                _add_edge(edges, source, url, "REQUESTED", timestamp, oid)
                service = refs.get("target")
                if service:
                    nodes.setdefault(service, _entity_node(service, "service", "external_entity_reference"))
                    _add_edge(edges, source, service, "ACCESSED_SERVICE", timestamp, oid)
            elif event["event_type"] == "auth.attempt":
                account = event["payload"]["account_entity_id"]; service = event["payload"].get("target_service_entity_id")
                nodes.setdefault(account, _entity_node(account, "account", "external_entity_reference"))
                if service:
                    nodes.setdefault(service, _entity_node(service, "service", "external_entity_reference"))
                    _add_edge(edges, account, service, "AUTHENTICATED_TO", timestamp, oid)
            elif event["event_type"] == "dns.query" and source:
                dns_domain = _ephemeral_entity_id("domain", event["payload"]["question_name"])
                nodes.setdefault(dns_domain, _entity_node(dns_domain, "domain", "ephemeral_graph_projection"))
                _add_edge(edges, source, dns_domain, "QUERIED", timestamp, oid)
    # Каноническая политика A′.1: сравниваются все неупорядоченные пары,
    # выбранные по стабильному ID, а не соседство во входном массиве.
    for left, right in combinations([row[0] for row in aligned], 2):
        relation, basis = _observation_order(left, right, epsilon, domain)
        if barrier:
            relation = "PRECEDES" if capture_order.left == left["bundle_id"] else "PRECEDES_REVERSED"
            basis = barrier
        if relation == "PRECEDES":
            _add_edge(edges, left["bundle_id"], right["bundle_id"], "PRECEDES", right["window"]["start"], right["bundle_id"], basis=basis)
        elif relation == "PRECEDES_REVERSED":
            _add_edge(edges, right["bundle_id"], left["bundle_id"], "PRECEDES", left["window"]["start"], left["bundle_id"], basis=basis)
        else:
            unknown_temporal_pairs.append({"left": left["bundle_id"], "right": right["bundle_id"], "relation": relation})
    if detections is not None and (len(detections) != len(observations)
                                    or len({d["result_id"] for d in detections}) != len(detections)):
        raise ContractError("graph detection inputs must be unique and aligned")
    for detection, observation in zip(detections or [], observations):
        verify_digest(detection)
        did = detection["result_id"]
        nodes[did] = {"node_id": did, "node_type": "detection_result", "entity_type": None, "canonical_ref": detection["canonical_digest"], "identity_scope": "artifact"}
        _add_edge(edges, did, observation["bundle_id"], "SUPPORTED_BY", observation["window"]["end"], observation["bundle_id"])
    docker_refs = sorted(docker_evidence_refs or [], key=lambda row: canonical_digest(row))
    for item in docker_refs:
        for container_id in item.get("container_ids", []):
            entity = _ephemeral_entity_id("container", container_id)
            nodes.setdefault(entity, _entity_node(entity, "container", "ephemeral_graph_projection"))
    base = {"schema_version": "interaction_graph_v2", "nodes": sorted(nodes.values(), key=lambda row: row["node_id"]), "edges": sorted(edges.values(), key=lambda row: (row["first_seen"], row["edge_type"], row["source"], row["target"])), "unknown_temporal_pairs": sorted(unknown_temporal_pairs, key=lambda row: (row["left"], row["right"], row["relation"])), "source_observations": sorted(row["bundle_id"] for row in observations), "docker_evidence_refs": docker_refs, "semantic_policy_version": SEMANTIC_POLICY_VERSION}
    result = with_digest(base, id_field="graph_id", id_prefix="graph")
    validate_interaction_graph(result)
    return result


def validate_interaction_graph(graph: dict[str, Any]) -> dict[str, Any]:
    version = graph.get("schema_version")
    if version == "interaction_graph_v1":
        validate_json_schema_instance("interaction_graph_v1.schema.json", graph)
    elif version == "interaction_graph_v2":
        validate_json_schema_instance("interaction_graph_v2.schema.json", graph)
    else:
        raise ContractError("unsupported interaction graph version")
    verify_digest(graph)
    node_ids = {row["node_id"] for row in graph["nodes"]}
    if len(node_ids) != len(graph["nodes"]) or any(row["node_type"] not in NODE_TYPES for row in graph["nodes"]):
        raise ContractError("invalid graph nodes")
    for node in graph["nodes"]:
        if node["node_type"] != "entity":
            continue
        if node.get("canonical_ref") is not None:
            raise ContractError("graph entity cannot claim canonical identity")
        if node.get("identity_scope") not in {"external_entity_reference", "ephemeral_graph_projection"}:
            raise ContractError("graph entity identity scope is required")
        if node["identity_scope"] == "ephemeral_graph_projection" and not node["node_id"].startswith("eph_"):
            raise ContractError("ephemeral graph entity identity mismatch")
        if node["identity_scope"] == "external_entity_reference" and not node["node_id"].startswith("ent_"):
            raise ContractError("external graph entity reference mismatch")
    observed = set(graph["source_observations"])
    entity_types = {node["node_id"]: node.get("entity_type") for node in graph["nodes"] if node["node_type"] == "entity"}
    for edge in graph["edges"]:
        if set(edge["observation_ids"]) - observed:
            raise ContractError("edge references foreign observation")
        if edge["edge_type"] in {"AUTHENTICATED_TO", "ACCESSED_SERVICE"} and entity_types.get(edge["target"]) != "service":
            raise ContractError("graph service target type mismatch")
        if edge["edge_type"] == "AUTHENTICATED_TO" and entity_types.get(edge["source"]) != "account":
            raise ContractError("graph authentication account mismatch")
        if edge["edge_type"] not in EDGE_TYPES or edge["source"] not in node_ids or edge["target"] not in node_ids or parse_time(edge["first_seen"]) > parse_time(edge["last_seen"]) or edge["count"] < 1:
            raise ContractError("invalid typed temporal graph edge")
        if version == "interaction_graph_v2" and edge["edge_type"] == "PRECEDES" and not edge.get("basis"):
            raise ContractError("PRECEDES edge requires temporal basis (T2)")
    if version == "interaction_graph_v2" and "unknown_temporal_pairs" not in graph:
        raise ContractError("interaction_graph_v2 requires unknown_temporal_pairs")
    if version == "interaction_graph_v2":
        sources = graph["source_observations"]
        observation_nodes = {row["node_id"] for row in graph["nodes"] if row["node_type"] == "observation"}
        if sources != sorted(sources) or set(sources) != observation_nodes:
            raise ContractError("graph source observations are not canonical")
        seen_pairs: set[tuple[str, str]] = set()
        for pair in graph["unknown_temporal_pairs"]:
            key = tuple(sorted((pair["left"], pair["right"])))
            if pair["left"] not in sources or pair["right"] not in sources or pair["left"] == pair["right"] or key in seen_pairs:
                raise ContractError("invalid unknown temporal pair")
            seen_pairs.add(key)
        provenance = TopologicalSorter()
        for edge in graph["edges"]:
            if edge["edge_type"] in {"OBSERVED_IN", "SUPPORTED_BY", "ASSOCIATED_WITH"}:
                provenance.add(edge["source"], edge["target"])
        try:
            provenance.prepare()
        except CycleError as exc:
            raise ContractError("provenance cycle") from exc
        ordering = TopologicalSorter()
        for edge in graph["edges"]:
            if edge["edge_type"] != "PRECEDES":
                continue
            a, b = edge["source"], edge["target"]
            key = tuple(sorted((a, b)))
            if key in seen_pairs or not {a, b} <= observation_nodes:
                raise ContractError("contradictory temporal pair")
            seen_pairs.add(key)
            ordering.add(b, a)
            basis = edge["basis"]
            if basis.get("source_refs") != list(key):
                raise ContractError("invalid temporal references")
            if basis.get("basis_kind") == "capture_barrier":
                if len(sources) != 2 or graph["semantic_policy_version"] not in {"1.3.0", SEMANTIC_POLICY_VERSION}:
                    raise ContractError("unsupported capture scope")
                validate_barrier(basis, a, b, {n["node_id"]: n["canonical_ref"] for n in graph["nodes"]})
            elif basis.get("basis_kind") == "event_time_extent":
                try:
                    left = tuple(map(parse_time, basis["left_extent"]))
                    right = tuple(map(parse_time, basis["right_extent"]))
                    epsilon = basis["epsilon_seconds"]
                    if (type(epsilon) not in (int, float) or not basis["ordering_domain"]
                            or left[0] > left[1] or right[0] > right[1]
                            or interval_relation(left, right, epsilon) != "PRECEDES"):
                        raise ContractError("invalid physical time order")
                except (KeyError, TypeError, IndexError, ValueError) as exc:
                    raise ContractError("invalid temporal basis") from exc
            else:
                raise ContractError("unsupported temporal evidence")
        if len(seen_pairs) != len(sources) * (len(sources) - 1) // 2:
            raise ContractError("incomplete graph temporal relations")
        try:
            ordering.prepare()
        except CycleError as exc:
            raise ContractError("temporal cycle") from exc
    assert_no_ground_truth_leakage(graph)
    return graph


def graph_feature_values(graph: dict[str, Any], previous_graph: dict[str, Any] | None = None) -> dict[str, float]:
    validate_interaction_graph(graph)
    entity_ids = {row["node_id"] for row in graph["nodes"] if row["node_type"] == "entity"}
    entity_types = {row["node_id"]: row.get("entity_type") for row in graph["nodes"]}
    edges = [row for row in graph["edges"] if row["source"] in entity_ids and row["target"] in entity_ids]
    out = Counter(row["source"] for row in edges); incoming = Counter(row["target"] for row in edges)
    weights = Counter(); neighbors: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        weights[edge["source"]] += edge["count"]; weights[edge["target"]] += edge["count"]
        neighbors[edge["source"]].add(edge["target"]); neighbors[edge["target"]].add(edge["source"])
    edge_types = Counter(row["edge_type"] for row in edges); total = len(edges)
    entropy = -sum((count/total)*math.log2(count/total) for count in edge_types.values()) if total else 0.0
    max_entropy = math.log2(len(edge_types)) if len(edge_types) > 1 else 1.0
    previous_degree = len(previous_graph["edges"]) if previous_graph else 0
    service_edges = [row for row in edges if entity_types.get(row["target"]) == "service"]
    service_counts = Counter(row["target"] for row in service_edges)
    account_host = defaultdict(set); host_account = defaultdict(set)
    for row in edges:
        if row["edge_type"] == "AUTHENTICATED_TO":
            account_host[row["source"]].add(row["target"]); host_account[row["target"]].add(row["source"])
    n = len(entity_ids)
    return {
        "out_degree": float(sum(out.values())), "in_degree": float(sum(incoming.values())), "weighted_degree": float(sum(weights.values())),
        "unique_neighbor_count": float(len(set().union(*neighbors.values())) if neighbors else 0), "edge_type_distribution": entropy/max_entropy if max_entropy else 0.0,
        "repeated_edge_ratio": sum(row["count"] > 1 for row in edges)/total if total else 0.0, "new_neighbor_ratio": sum(row["count"] == 1 for row in edges)/total if total else 0.0,
        "degree_change": float(len(graph["edges"]) - previous_degree), "local_density": total/(n*(n-1)) if n > 1 else 0.0,
        "temporal_edge_recurrence": sum(len(row["observation_ids"]) > 1 for row in edges)/total if total else 0.0,
        "service_concentration": max(service_counts.values(), default=0)/len(service_edges) if service_edges else 0.0,
        "account_host_fan_out": sum(map(len, account_host.values()))/len(account_host) if account_host else 0.0,
        "host_account_fan_in": sum(map(len, host_account.values()))/len(host_account) if host_account else 0.0,
    }


def attach_reasoning_nodes(graph: dict[str, Any], correlation: dict[str, Any], incident: dict[str, Any]) -> dict[str, Any]:
    """Добавляет к копии графа результаты reasoning, не меняя входной граф."""
    validate_interaction_graph(graph)
    verify_digest(correlation)
    verify_digest(incident)
    if (correlation["graph_ref"] != {"graph_id": graph["graph_id"], "canonical_digest": graph["canonical_digest"]}
            or incident["correlation_results"] != [correlation["correlation_id"]]
            or incident["observations"] != graph["source_observations"]):
        raise ContractError("inconsistent reasoning graph provenance")
    nodes = {row["node_id"]: deepcopy(row) for row in graph["nodes"]}
    nodes[correlation["correlation_id"]] = {"node_id":correlation["correlation_id"],"node_type":"correlation_result","entity_type":None,"canonical_ref":correlation["canonical_digest"],"identity_scope":"artifact"}
    nodes[incident["candidate_id"]] = {"node_id":incident["candidate_id"],"node_type":"incident_candidate","entity_type":None,"canonical_ref":incident["canonical_digest"],"identity_scope":"artifact"}
    edge_map = {(row["source"],row["target"],row["edge_type"],row["direction"]):deepcopy(row) for row in graph["edges"]}
    end = correlation["time_range"]["end"]
    for observation in correlation["linked_observations"]:
        _add_edge(edge_map, correlation["correlation_id"], observation["bundle_id"], "ASSOCIATED_WITH", end, observation["bundle_id"])
    # D6: CONTRADICTS привязывается к наблюдениям-источникам противоречия,
    # а не к последнему связанному наблюдению.
    contradiction_sources = sorted({ref for row in correlation["contradictory_evidence"] for ref in row.get("observation_refs", [])})
    for target in contradiction_sources:
        if target in nodes:
            _add_edge(edge_map, correlation["correlation_id"], target, "CONTRADICTS", end, target)
    for observation in correlation["linked_observations"]:
        _add_edge(edge_map, incident["candidate_id"], correlation["correlation_id"], "SUPPORTED_BY", end, observation["bundle_id"])
    version = graph["schema_version"]
    base={"schema_version":version,"nodes":sorted(nodes.values(),key=lambda row:row["node_id"]),"edges":sorted(edge_map.values(),key=lambda row:(row["first_seen"],row["edge_type"],row["source"],row["target"])),"source_observations":graph["source_observations"],"docker_evidence_refs":graph["docker_evidence_refs"]}
    if version == "interaction_graph_v2":
        base["unknown_temporal_pairs"]=deepcopy(graph.get("unknown_temporal_pairs", [])); base["semantic_policy_version"]=graph["semantic_policy_version"]
    result=with_digest(base,id_field="graph_id",id_prefix="graph"); return validate_interaction_graph(result)
