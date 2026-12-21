"""Read vNext objects without elevating source-local assertions to facts."""
from tools.vnext import context, telemetry, detection, features, graph, correlation
from tools.vnext.contracts import validate_json_schema_instance

from .identity import Row, check, digest, index

KINDS = {
    "normalized_security_event_v1": ("event_id", telemetry.validate_normalized_event),
    "observation_bundle_v1": ("bundle_id", telemetry.validate_observation_bundle),
    "feature_bundle_v1": ("feature_bundle_id", features.validate_feature_bundle),
    "detection_result_v2": ("result_id", detection.validate_detection_result),
    "interaction_graph_v2": ("graph_id", graph.validate_interaction_graph),
    "context_profile_v1": ("profile_id", None),
    "context_fact_v1": ("fact_id", None),
    "entity_resolution_v1": ("resolution_id", None),
    "correlation_result_v3": ("correlation_id", correlation.validate_correlation_result),
}


def from_vnext(objects: list[Row], case_id: str, as_of: str) -> Row:
    events, entities = [], {}
    for row in objects:
        if row.get("schema_version") != "normalized_security_event_v1":
            continue
        telemetry.validate_normalized_event(row)
        source = "src:" + digest(row["source"])
        refs = []
        for ref in row["entity_refs"]:
            kind = {"ip": "IPAddress"}.get(ref["entity_type"], ref["entity_type"].capitalize())
            key = "local:" + digest([source, ref["entity_id"], kind])
            entities[key] = dict(id=key, source=source, namespace=source, scope=case_id,
                                 type=kind, kind="local", value=ref["entity_id"])
            refs.append(key)
        t = row["temporal"]
        events.append(dict(id=row["event_id"], source=source, entities=sorted(set(refs)),
                           time=t["event_timestamp"], ingestion=t["ingest_timestamp"],
                           type=row["event_type"], raw_digest=row["provenance"]["raw_evidence"]["sha256"]))
    return dict(schema_version="case_v1", case_id=case_id, as_of=as_of, events=events,
                entities=list(entities.values()), vnext=objects)


def inspect_imports(doc: Row) -> tuple[list, list]:
    imports, mappings, objects = [], [], {}
    events = index(doc["events"])
    entities = index(doc["entities"])
    for row in doc["vnext"]:
        version = row.get("schema_version")
        check(version in KINDS, "unsupported vNext contract")
        field, validator = KINDS[version]
        validate_json_schema_instance(version + ".schema.json", row)
        telemetry.verify_digest(row)
        telemetry.assert_no_ground_truth_leakage(row)
        key = row[field]
        check(key not in objects, "duplicate vNext ID")
        objects[key] = row
        if version == "normalized_security_event_v1":
            expected = from_vnext([row], doc["case_id"], doc["as_of"])
            check(events.get(key) == expected["events"][0] and
                  all(entities.get(e["id"]) == e for e in expected["entities"]), "changed projection")
    for key, row in objects.items():
        version = row["schema_version"]
        _, validator = KINDS[version]
        barrier = any(r.get("basis", {}).get("basis_kind") == "capture_barrier"
                      for r in row.get("temporal_relations", []) + row.get("edges", []))
        refs = []
        if version == "context_profile_v1":
            check(context.build_context_profile(row["facts"],row["as_of"]) == row, "context mismatch")
            check(len({f["fact_id"] for f in row["facts"]}) == len(row["facts"]), "duplicate fact")
            for fact in row["facts"]:
                check(objects.get(fact["fact_id"],fact) == fact, "changed context fact")
        elif version == "observation_bundle_v1":
            refs = [x["event_id"] for x in row["event_refs"]]
            telemetry.validate_observation_bundle(row, events=[objects[x] for x in refs if x in objects])
        elif validator and (not barrier or version == "interaction_graph_v2"):
            validator(row)
        for name, field in (("observation_ref", "bundle_id"), ("feature_bundle_ref", "feature_bundle_id"),
                            ("graph_ref", "graph_id")):
            if name in row:
                ref = row[name]
                refs.append(ref[field])
                if ref[field] in objects:
                    check(objects[ref[field]]["canonical_digest"] == ref["canonical_digest"], "foreign digest")
        if version == "feature_bundle_v1" and refs[0] in objects:
            obs = objects[refs[0]]
            check(obs["schema_version"] == "observation_bundle_v1" and
                  obs["raw_evidence_refs"] == row["raw_evidence_refs"], "foreign raw evidence")
        if version == "detection_result_v2" and refs[0] in objects:
            bundle = objects[refs[0]]
            check(bundle["schema_version"] == "feature_bundle_v1", "foreign feature type")
            refs.append(bundle["observation_ref"]["bundle_id"])
        refs.extend(row.get("source_observations", []))
        if version == "correlation_result_v3":
            for name, field in (("linked_observations", "bundle_id"), ("linked_feature_bundles", "feature_bundle_id"),
                                ("linked_detection_results", "result_id")):
                for ref in row[name]:
                    refs.append(ref[field])
                    if ref[field] in objects:
                        check(objects[ref[field]]["canonical_digest"] == ref["canonical_digest"], "foreign correlation")
            if row["context_ref"]:
                cid = row["context_ref"]["profile_id"]
                refs.append(cid)
                if cid in objects:
                    check(objects[cid]["schema_version"] == "context_profile_v1" and
                          objects[cid]["canonical_digest"] == row["context_ref"]["canonical_digest"],"foreign context")
            if not barrier and set(refs) <= objects.keys():
                source_graph = objects[row["graph_ref"]["graph_id"]]
                if any(edge.get("basis", {}).get("basis_kind") == "capture_barrier"
                       for edge in source_graph["edges"]):
                    imports.append(dict(id=key,version=version,digest=row["canonical_digest"],
                                        parents=refs,status="UNVERIFIED",abstention=row["abstention"]))
                    continue
                observations = [objects[x["bundle_id"]] for x in row["linked_observations"]]
                correlation.validate_correlation_result(
                    row, graph=source_graph, observations=observations,
                    context=objects[cid] if row["context_ref"] else None,
                    features=[objects[x["feature_bundle_id"]] for x in row["linked_feature_bundles"]],
                    detections=[objects[x["result_id"]] for x in row["linked_detection_results"]])
                if any(ref["event_id"] not in objects for o in observations for ref in o["event_refs"]):
                    imports.append(dict(id=key,version=version,digest=row["canonical_digest"],
                                        parents=refs,status="MISSING_SOURCE",abstention=row["abstention"]))
                    continue
                for candidate in correlation.map_attack_evidence(row)["candidates"]:
                    mappings.append(dict(candidate, correlation=key, status="HYPOTHESIS",
                                         limitation="Инженерный набор, требуется проверка первичных данных"))
        imports.append(dict(id=key, version=version, digest=row["canonical_digest"], parents=refs,
                            status="UNVERIFIED" if barrier or version in ("context_fact_v1","context_profile_v1","entity_resolution_v1") else "MISSING_SOURCE" if set(refs)-objects.keys()
                            else "PARTIALLY_VERIFIED", abstention=row.get("abstention")))
    return imports, mappings
