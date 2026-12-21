"""Проверки без внешнего корпуса."""

import unittest
from jsonschema import Draft202012Validator
from tools.incident_intelligence import analytical as a
from tools.incident_intelligence.identity import SCHEMA, digest
from tools.incident_intelligence.demo import stamp, scenario
from tools.incident_intelligence.campaign import identities, sequences, cards, claim
from tools.incident_intelligence.benchmark import sample
from tools.incident_intelligence import (
    build_incident_candidate,
    validate_incident,
    export,
    reconstruct,
    from_vnext,
)
from tools.vnext.context import build_context_fact, build_context_profile
from ml.tests.test_incident_intelligence_vnext import records


def result(state, **changes):
    r = dict(
        schema_version="analytical_result_v1",
        observation_id="window",
        detector_id=state,
        detector_version="v1",
        configuration="fixed",
        model_origin="test",
        feature_set="v1",
        applicability="NOT_APPLICABLE" if state == "NOT_APPLICABLE" else "APPLICABLE",
        decision=state,
        score=None,
        semantics="UNKNOWN",
        calibration="UNKNOWN",
        threshold=None,
        coverage="PARTIAL",
        reasons=["missing"] if state == "ABSTAIN" else [],
        quality="LIMITED",
        missing=["dns"],
        contradictions=[],
        limitations=[],
        evidence=["e"],
        window=dict(start=stamp(1), end=stamp(2)),
        checksums=dict.fromkeys(["features", "observation", "output"], "a" * 64),
    )
    r.update(changes)
    return dict(r, id=digest(r))


class Integration(unittest.TestCase):
    def test_contract(self):
        for schema in (SCHEMA, a.SCHEMA):
            Draft202012Validator.check_schema(schema)
        rows = [result(k) for k in a.SCHEMA["properties"]["decision"]["enum"]]
        self.assertEqual(len(a.summarize(rows)["methods"]), 7)
        with self.assertRaises(ValueError):
            a.candidate(rows, grounds="")
        packet = a.candidate(rows, grounds="Ручная проверка")
        self.assertEqual(packet["report"]["category"], "DISAGREEMENT")
        card = packet["card"]
        validate_incident(card)
        self.assertEqual(card["incident_status"], "CANDIDATE")
        self.assertEqual(card["confidence_type"], "NOT_ASSESSED")
        self.assertFalse(
            card["reconstruction"]["sequences"][0]["hypotheses"][0]["support"]
        )

    def test_reject(self):
        for r in [
            result("ABSTAIN", reasons=[]),
            result("NEGATIVE", evidence=[]),
            result("UNKNOWN", semantics="CALIBRATED_PROBABILITY", score=0.5),
            dict(result("UNKNOWN"), decision="NEGATIVE"),
        ]:
            with self.assertRaises(ValueError):
                a.validate(r)
        with self.assertRaises(ValueError):
            a.summarize(
                [result("NEGATIVE"), result("POSITIVE", observation_id="other")]
            )

    def test_profile(self):
        e, o = records()
        f = build_context_fact(
            o["entity_refs"][0],
            "role",
            "demo",
            source="test",
            provenance={},
            trust="OBSERVED",
            first_seen=stamp(1),
            last_seen=stamp(2),
        )
        profile = build_context_profile([f], stamp(3))
        g = reconstruct(from_vnext([e, profile], "case", stamp(5)))
        self.assertIn("UNVERIFIED", [r["status"] for r in g["imports"]])
        self.assertFalse(g["attack"])

    def test_loss(self):
        for run in sequences().values():
            self.assertEqual(run["f1"], 1)
            self.assertEqual(run["bad_precedes"], 0)
            self.assertGreater(run["counts"]["UNKNOWN"], 0)
            self.assertNotIn("CAUSES", run["counts"])

    def test_identity(self):
        for report in identities().values():
            self.assertEqual(report["counts"]["incorrect"], 0)
            self.assertEqual(report["false_merge"], 0)

    def test_claims(self):
        self.assertEqual(cards()["broken"], 0)
        graph = {"dependencies": {"e": [], "d": ["e"]}}
        self.assertEqual(claim("bad", [], graph, set()), "unsupported")
        self.assertEqual(claim("e", [], graph, set()), "unverifiable")
        self.assertEqual(claim("e", [], graph, {"e"}), "supported")

    def test_large(self):
        doc = sample(100)
        doc["events"][0]["description"] = "<script>alert(1)</script>"
        card = build_incident_candidate(doc)
        html = export(card, "html")
        self.assertIn("Граф целиком", html)
        self.assertNotIn("<script>", html)
        self.assertIn("e00099", export(card, "json"))
        card["inputs"][0]["events"][0]["sequence"] = -1
        with self.assertRaises(ValueError):
            validate_incident(card)

    def test_unknown_and_duplicate(self):
        doc = scenario(11)
        doc["events"][0].pop("epsilon")
        self.assertNotIn("PRECEDES", [x["type"] for x in reconstruct(doc)["relations"]])
        doc["events"] *= 2
        with self.assertRaises(ValueError):
            reconstruct(doc)
