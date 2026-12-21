from __future__ import annotations

from copy import deepcopy

import pytest

from tools.vnext.evidence import ClockBound, snapshot

from tools.vnext.context import build_stable_entity, resolve_entity_references
from tools.vnext.contracts import ContractError, canonical_digest
from tools.vnext.correlation import correlate, validate_correlation_result
from tools.vnext.detection import detect
from tools.vnext.evidence import derived_evidence_id, parse_time
from tools.vnext.features import build_feature_bundle
from tools.vnext.graph import build_interaction_graph
from tools.vnext.scenarios.registry import load_wave1_registry
from tools.vnext.scenarios.runtime import TargetCapabilities, _service_entity_id, run_smoke
from tools.vnext.telemetry import validate_observation_bundle, with_digest


DOMAIN = "wave1-loopback"
GUARANTEE = object()


@pytest.fixture(scope="module")
def credential_sample():
    definition = next(
        row for row in load_wave1_registry()["scenarios"]
        if row["scenario_id"] == "scenario_credential_brute_force"
    )
    return run_smoke(definition, seed=202)


def _ordered_auth_and_access(sample):
    auth = next(row for row in sample["events"] if row["event_type"] == "auth.attempt")
    access = next(
        row for row in sample["events"]
        if row["event_type"] == "network.flow"
        and parse_time(row["temporal"]["event_timestamp"])
        > parse_time(auth["temporal"]["event_timestamp"])
    )
    return auth, access


def _single_event_observation(sample, event, *, domain=DOMAIN):
    original = sample["observation_bundle"]
    base = {
        key: deepcopy(value)
        for key, value in original.items()
        if key not in {"bundle_id", "canonical_digest"}
    }
    event_time = event["temporal"]["event_timestamp"]
    ingest_time = event["temporal"]["ingest_timestamp"]
    base["window"] = {"start": event_time, "end": event_time, "ordering_domain": domain}
    base["temporal_summary"] = {"event_time": event_time, "ingest_time": ingest_time}
    base["event_refs"] = [{"event_id": event["event_id"], "canonical_digest": event["canonical_digest"]}]
    base["aggregation"]["event_count"] = 1
    base["telemetry_capability_refs"] = [event["event_type"]]
    result = with_digest(base, id_field="bundle_id", id_prefix="obs")
    return validate_observation_bundle(result, events=[event])


def _replace_target(event, entity_id):
    base = {
        key: deepcopy(value)
        for key, value in event.items()
        if key not in {"event_id", "canonical_digest"}
    }
    target = next(ref for ref in base["entity_refs"] if ref["role"] == "target")
    target["entity_id"] = entity_id
    if base["event_type"] == "auth.attempt":
        base["payload"]["target_service_entity_id"] = entity_id
    return with_digest(base, id_field="event_id", id_prefix="evt")


def _service(name, *, namespace="lab", port=8080, provenance="target-capability"):
    return build_stable_entity(
        "service",
        {"kind": "service", "name": name, "port": port, "protocol": "tcp"},
        namespace=namespace,
        provenance_scope=provenance,
    )["entity_id"]


def _pipeline(sample, events, *, domains=(DOMAIN, DOMAIN), guarantee=GUARANTEE):
    observations = [
        _single_event_observation(sample, event, domain=domain)
        for event, domain in zip(events, domains)
    ]
    if guarantee is GUARANTEE:
        guarantee = {DOMAIN: ClockBound(DOMAIN, 0.0, snapshot(observations), "synthetic")}
    windows = [[event] for event in events]
    graph = build_interaction_graph(observations, windows, clock_guarantees=guarantee)
    features = [
        build_feature_bundle(observation, window, interaction_graph=graph)
        for observation, window in zip(observations, windows)
    ]
    detections = [detect(bundle)[0] for bundle in features]
    result = correlate(
        observations,
        features,
        detections,
        graph,
        None,
        clock_guarantees=guarantee,
    )
    return observations, graph, features, detections, result


def _lateral(result):
    return [
        row for row in result["hypotheses"]
        if row["hypothesis_id"] == "possible_lateral_activity"
    ]


def test_positive_lateral_requires_exact_service_order_and_provenance(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    _, graph, _, _, result = _pipeline(credential_sample, [auth, access])

    assert _lateral(result)
    exact = [row for row in result["identity_resolutions"] if row["state"] == "EXACT"]
    assert exact
    lateral_evidence = next(
        row for row in result["supporting_evidence"]
        if row["evidence_id"] in _lateral(result)[0]["evidence_refs"]
    )
    assert {ref["ref_type"] for ref in lateral_evidence["derived_from"]} == {
        "graph_edge", "entity_resolution"
    }
    edge_digests = {canonical_digest(row) for row in graph["edges"]}
    assert all(set(row["provenance_refs"]) <= edge_digests for row in exact)


def test_similar_but_unbound_service_remains_unresolved(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    unrelated = _service("other-target", namespace="other-lab", port=8080)
    access = _replace_target(access, unrelated)
    _, _, _, _, result = _pipeline(credential_sample, [auth, access])

    assert not _lateral(result)
    assert any(row["state"] == "UNRESOLVED" for row in result["identity_resolutions"])
    assert any(row.get("kind") == "lateral_identity_unresolved" for row in result["unknowns"])


@pytest.mark.parametrize(
    ("auth_service", "access_service"),
    [
        (_service("shared-local-service", namespace="tenant-a"), _service("shared-local-service", namespace="tenant-b")),
        (_service("reused-endpoint", provenance="run-a"), _service("reused-endpoint", provenance="run-b")),
        (_service("same-host", port=8080), _service("same-host", port=8443)),
    ],
    ids=["same-ip-different-namespace", "reused-ip-and-port", "different-service-port"],
)
def test_endpoint_ambiguity_remains_unresolved_end_to_end(credential_sample, auth_service, access_service):
    auth, access = _ordered_auth_and_access(credential_sample)
    auth = _replace_target(auth, auth_service)
    access = _replace_target(access, access_service)
    _, _, _, _, result = _pipeline(credential_sample, [auth, access])
    assert not _lateral(result)
    assert all(row["state"] == "UNRESOLVED" for row in result["identity_resolutions"])


def test_reused_endpoint_in_different_target_instances_has_different_identity():
    common = {
        "target_id": "docker-target",
        "host": "10.0.0.8",
        "http_port": 8080,
        "tcp_ports": (8080,),
        "capabilities": frozenset({"http_service"}),
        "network_scope": "docker_internal",
    }
    first = TargetCapabilities(**common, instance_id="run-a")
    second = TargetCapabilities(**common, instance_id="run-b")
    assert _service_entity_id(first, 8080) != _service_entity_id(second, 8080)
    assert _service_entity_id(first, 8080) == _service_entity_id(first, 8080)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (_service("host-a", namespace="tenant-a"), _service("host-a", namespace="tenant-b")),
        (_service("host-a", port=80), _service("host-a", port=443)),
        (_service("shared-ip", provenance="lease-1"), _service("shared-ip", provenance="lease-2")),
        (_service("service-a"), _service("service-b")),
    ],
    ids=["same-local-ip-different-namespace", "different-services-one-host", "ip-reuse", "nat-shared-address"],
)
def test_ambiguous_endpoint_cases_are_not_merged(left, right):
    resolution = resolve_entity_references(
        left,
        right,
        left_type="service",
        right_type="service",
        left_namespace="external_entity_reference",
        right_namespace="external_entity_reference",
        provenance_refs=["edge-auth", "edge-access"],
    )
    assert resolution["state"] == "UNRESOLVED"


def test_one_service_with_multiple_endpoints_needs_explicit_binding():
    primary = _service("multi-endpoint", port=8080)
    secondary = _service("multi-endpoint", port=8443)
    resolution = resolve_entity_references(
        primary,
        secondary,
        left_type="service",
        right_type="service",
        left_namespace="external_entity_reference",
        right_namespace="external_entity_reference",
        provenance_refs=["edge-auth", "edge-access"],
    )
    assert resolution["state"] == "UNRESOLVED"
    assert "no_explicit_identity_binding" in resolution["reasons"]


def test_missing_or_conflicting_identity_provenance_cannot_confirm_identity():
    service = _service("target")
    missing = resolve_entity_references(
        service,
        service,
        left_type="service",
        right_type="service",
        left_namespace="external_entity_reference",
        right_namespace="external_entity_reference",
        provenance_refs=["only-one-source"],
    )
    conflicting = resolve_entity_references(
        service,
        service,
        left_type="service",
        right_type="host",
        left_namespace="external_entity_reference",
        right_namespace="external_entity_reference",
        provenance_refs=["edge-auth", "edge-access"],
    )
    assert missing["state"] == "UNRESOLVED"
    assert conflicting["state"] == "UNRESOLVED"


def test_exact_identity_without_verified_clock_stays_unknown(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    _, _, _, _, result = _pipeline(credential_sample, [auth, access], guarantee=None)
    assert not _lateral(result)
    assert any(row.get("kind") == "lateral_temporal_order_unproven" for row in result["unknowns"])


def test_different_clock_domains_stay_unknown(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    guarantees = {
        DOMAIN: {"verified": True, "scope": "event_time", "epsilon_seconds": 0.0},
        "other-clock": {
            "domain": "other-clock", "scope": "event_time",
            "verified": True, "epsilon_seconds": 0.0,
        },
    }
    with pytest.raises(ContractError, match="ordering domains differ"):
        _pipeline(
            credential_sample,
            [auth, access],
            domains=(DOMAIN, "other-clock"),
            guarantee=guarantees,
        )


def test_auth_only_or_access_only_does_not_create_lateral(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    for pair in ([auth, _replace_target(auth, _service("second-auth"))], [access, deepcopy(access)]):
        if pair[1]["event_id"] == pair[0]["event_id"]:
            pair[1] = _replace_target(pair[1], _service("second-access"))
        _, _, _, _, result = _pipeline(credential_sample, pair)
        assert not _lateral(result)


def test_permutations_repeated_run_and_other_hypotheses_are_stable(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    first = _pipeline(credential_sample, [auth, access])[-1]
    repeated = _pipeline(credential_sample, [auth, access])[-1]
    reversed_result = _pipeline(credential_sample, [access, auth])[-1]
    assert first == repeated == reversed_result

    unrelated = _replace_target(access, _service("unrelated"))
    negative = _pipeline(credential_sample, [auth, unrelated])[-1]
    positive_other = {
        row["hypothesis_id"]: row["support_score"]
        for row in first["hypotheses"]
        if row["hypothesis_id"] != "possible_lateral_activity"
    }
    negative_other = {
        row["hypothesis_id"]: row["support_score"]
        for row in negative["hypotheses"]
        if row["hypothesis_id"] != "possible_lateral_activity"
    }
    assert positive_other == negative_other


def test_damaged_identity_resolution_digest_is_rejected(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    observations, graph, features, detections, result = _pipeline(credential_sample, [auth, access])
    damaged = deepcopy(result)
    damaged["identity_resolutions"][0]["canonical_digest"] = "0" * 64
    damaged = with_digest(
        {key: value for key, value in damaged.items() if key not in {"correlation_id", "canonical_digest"}},
        id_field="correlation_id",
        id_prefix="correlation",
    )
    with pytest.raises(ContractError):
        validate_correlation_result(
            damaged,
            observations=observations,
            features=features,
            detections=detections,
            graph=graph,
            context=None,
        )


def test_forged_identity_binding_is_rejected_even_with_valid_digest(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    observations, graph, features, detections, result = _pipeline(credential_sample, [auth, access])
    forged = deepcopy(result)
    resolution = forged["identity_resolutions"][0]
    resolution["left_entity_id"] = _service("forged-target")
    forged["identity_resolutions"][0] = with_digest(
        {key: value for key, value in resolution.items() if key not in {"resolution_id", "canonical_digest"}},
        id_field="resolution_id",
        id_prefix="resolution",
    )
    forged = with_digest(
        {key: value for key, value in forged.items() if key not in {"correlation_id", "canonical_digest"}},
        id_field="correlation_id",
        id_prefix="correlation",
    )
    with pytest.raises(ContractError, match="unresolved identity resolution provenance reference|does not match graph provenance"):
        validate_correlation_result(
            forged,
            observations=observations,
            features=features,
            detections=detections,
            graph=graph,
            context=None,
        )


def test_resolution_cannot_support_evidence_from_other_graph_edges(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    observations, graph, features, detections, result = _pipeline(credential_sample, [auth, access])
    forged = deepcopy(result)
    hypothesis = _lateral(forged)[0]
    item = next(row for row in forged["supporting_evidence"] if row["evidence_id"] in hypothesis["evidence_refs"])
    old_id = item["evidence_id"]
    replacement = next(row for row in graph["edges"] if row["edge_type"] == "CONNECTED_TO")
    graph_refs = [ref for ref in item["derived_from"] if ref["ref_type"] == "graph_edge"]
    graph_refs[-1]["edge_digest"] = canonical_digest(replacement)
    item["evidence_id"] = derived_evidence_id("cev", item["kind"], item["value"], item["derived_from"])
    hypothesis["evidence_refs"] = [item["evidence_id"] if ref == old_id else ref for ref in hypothesis["evidence_refs"]]
    forged = with_digest(
        {key: value for key, value in forged.items() if key not in {"correlation_id", "canonical_digest"}},
        id_field="correlation_id",
        id_prefix="correlation",
    )
    with pytest.raises(ContractError, match="resolution and evidence graph edges differ"):
        validate_correlation_result(
            forged,
            observations=observations,
            features=features,
            detections=detections,
            graph=graph,
            context=None,
        )


def test_lateral_hypothesis_cannot_drop_resolution_provenance(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    observations, graph, features, detections, result = _pipeline(credential_sample, [auth, access])
    forged = deepcopy(result)
    hypothesis = _lateral(forged)[0]
    item = next(row for row in forged["supporting_evidence"] if row["evidence_id"] in hypothesis["evidence_refs"])
    old_id = item["evidence_id"]
    item["derived_from"] = [ref for ref in item["derived_from"] if ref["ref_type"] != "entity_resolution"]
    item["evidence_id"] = derived_evidence_id("cev", item["kind"], item["value"], item["derived_from"])
    hypothesis["evidence_refs"] = [item["evidence_id"] if ref == old_id else ref for ref in hypothesis["evidence_refs"]]
    forged = with_digest(
        {key: value for key, value in forged.items() if key not in {"correlation_id", "canonical_digest"}},
        id_field="correlation_id",
        id_prefix="correlation",
    )
    with pytest.raises(ContractError, match="requires identity resolution provenance"):
        validate_correlation_result(
            forged,
            observations=observations,
            features=features,
            detections=detections,
            graph=graph,
            context=None,
        )


def test_standalone_validator_rejects_unresolved_resolution_reference(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    _, _, _, _, result = _pipeline(credential_sample, [auth, access])
    forged = deepcopy(result)
    forged["identity_resolutions"] = []
    forged = with_digest(
        {key: value for key, value in forged.items() if key not in {"correlation_id", "canonical_digest"}},
        id_field="correlation_id",
        id_prefix="correlation",
    )
    with pytest.raises(ContractError, match="unresolved identity resolution provenance reference"):
        validate_correlation_result(forged)


def test_legacy_correlation_result_v2_remains_validatable(credential_sample):
    auth, access = _ordered_auth_and_access(credential_sample)
    access = _replace_target(access, _service("legacy-unrelated"))
    observations, graph, features, detections, result = _pipeline(credential_sample, [auth, access])
    legacy = deepcopy(result)
    legacy["schema_version"] = "correlation_result_v2"
    legacy.pop("identity_resolutions")
    legacy = with_digest(
        {key: value for key, value in legacy.items() if key not in {"correlation_id", "canonical_digest"}},
        id_field="correlation_id",
        id_prefix="correlation",
    )
    assert validate_correlation_result(
        legacy,
        observations=observations,
        features=features,
        detections=detections,
        graph=graph,
        context=None,
    )["schema_version"] == "correlation_result_v2"


def test_repeated_observation_delivery_is_rejected(credential_sample):
    auth, _ = _ordered_auth_and_access(credential_sample)
    observation = _single_event_observation(credential_sample, auth)
    with pytest.raises(ContractError, match="unique observations"):
        build_interaction_graph([observation, observation], [[auth], [auth]], clock_guarantees=None)
