"""Exercise the existing pure vNext builders on synthetic records."""
import unittest

from tools.vnext.context import build_context_fact, resolve_entity_references
from tools.vnext.telemetry import with_digest
from tools.vnext.graph import build_interaction_graph
from tools.vnext.features import build_feature_bundle
from tools.vnext.detection import detect
from tools.vnext.correlation import correlate
from tools.incident_intelligence import from_vnext, reconstruct
from tools.incident_intelligence.demo import stamp


def records(offset=0):
    h = str(1+offset)*64
    raw = dict(evidence_id="raw_"+h,sha256=h)
    source = dict(source_type="test",source_product="test",source_component="test",
                  collector="sensor",collector_version="1")
    event = with_digest(dict(
        schema_version="normalized_security_event_v1",event_type="network.connection",
        stage="normalized",source=source,entity_refs=[dict(role="source",entity_id="ent_"+h,entity_type="ip")],
        temporal=dict(event_timestamp=stamp(1+offset),ingest_timestamp=stamp(2+offset),ordering=dict(domain="s",sequence=1)),
        action=dict(name="connect",outcome="unknown",status="observed"),
        payload=dict(namespace="network.connection",source=dict(ip="192.0.2.1",port=41000),
                     destination=dict(ip="192.0.2.2",port=80),transport="tcp"),
        provenance=dict(source_record_id="1",raw_evidence=dict(raw,artifact_type="log",size_bytes=1,locator="demo.log"),
                        transformation_chain=[dict(stage=s,component="test",version="1",input_digest=h,output_digest=h)
                                              for s in ("parsed","normalized")]),enrichments=[]),
        id_field="event_id",id_prefix="evt")
    obs = with_digest(dict(
        schema_version="observation_bundle_v1",window=dict(start=stamp(offset),end=stamp(2+offset),ordering_domain="s"),
        temporal_summary=dict(event_time=stamp(1+offset),ingest_time=stamp(2+offset)),
        event_refs=[dict(event_id=event["event_id"],canonical_digest=event["canonical_digest"])],
        entity_refs=["ent_"+h],aggregation=dict(method="window",builder="test",builder_version="1",
                                                causal=False,event_count=1),
        telemetry_capability_refs=["network.connection"],raw_evidence_refs=[raw],feature_generation_refs=[],
        correlation_context=dict(correlation_keys=[],parent_bundle_refs=[]),ground_truth_included=False),
        id_field="bundle_id",id_prefix="obs")
    return event, obs


class Compatibility(unittest.TestCase):
    def test_pipeline(self):
        e,o = records()
        e2,o2 = records(3)
        graph = build_interaction_graph([o,o2],[[e],[e2]])
        features = [build_feature_bundle(obs,[ev],interaction_graph=graph) for obs,ev in ((o,e),(o2,e2))]
        detections = [detect(f)[0] for f in features]
        correlation = correlate([o,o2],features,detections,graph,None)
        key = o["entity_refs"][0]
        fact = build_context_fact(key,"role","demo",source="test",provenance={},trust="OBSERVED",
                                  first_seen=stamp(1),last_seen=stamp(2))
        resolution = resolve_entity_references(key,key,left_type="ip",right_type="ip",
                                               left_namespace="test",right_namespace="test",provenance_refs=["p"])
        docs = [e,o,e2,o2,graph,*features,*detections,correlation,fact,resolution]
        g = reconstruct(from_vnext(docs,"case",stamp(5)))
        self.assertEqual(len(g["imports"]),12)
        self.assertEqual(g["roots"],sorted([e["event_id"],e2["event_id"]]))
        self.assertEqual(g["resolutions"][0]["status"],"UNRESOLVED")

    def test_invalid_import(self):
        e,o = records()
        d = from_vnext([e,o],"case",stamp(5))
        d["events"][0]["source"]="other"
        with self.assertRaises(ValueError):
            reconstruct(d)
        o["canonical_digest"]="0"*64
        with self.assertRaises(ValueError):
            reconstruct(from_vnext([e,o],"case",stamp(5)))
        with self.assertRaises(ValueError):
            reconstruct(from_vnext([e,dict(schema_version="future")],"case",stamp(5)))
