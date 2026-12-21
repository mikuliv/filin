import json
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from tools.incident_intelligence import (
    build_incident_candidate as build, export, reconstruct, resolve_entities, review,
    validate_incident, verify_evidence,
)
from tools.incident_intelligence.__main__ import local, unique
from tools.incident_intelligence.demo import assertion, demonstrate, entity, scenario, stamp
from tools.incident_intelligence.identity import SCHEMA, digest
from jsonschema import Draft202012Validator


class Identity(unittest.TestCase):
    def setUp(self):
        self.doc = scenario(6)
        self.doc["assertions"] = [assertion("a","e1","asset")]

    def status(self):
        return resolve_entities(self.doc)[0]["status"]

    def test_scoped_identity(self):
        target = resolve_entities(self.doc)[0]["candidates"]
        for field in ("namespace", "scope", "type"):
            with self.subTest(field=field):
                d = deepcopy(self.doc)
                d["entities"][0][field] = "Account"
                self.assertNotEqual(target,resolve_entities(d)[0]["candidates"])

    def test_no_transitivity_or_implicit_name_merge(self):
        for kind in ("NetworkInterface","Account","IPAddress","Service","ServiceInstance","NetworkEndpoint"):
            doc = scenario(6)
            doc["entities"] += [entity("b",kind,"same"),entity("c",kind,"same")]
            doc["events"][0]["entities"] += ["b","c"]
            doc["assertions"] = [assertion("a","e1","b","alias"),
                                 dict(assertion("ab","e1","c","name"),entity="b")]
            rows = {r["entity"]:r for r in resolve_entities(doc) if r["event"]=="e1"}
            self.assertEqual(rows["c"]["status"],"UNRESOLVED")
            self.assertNotEqual(rows["node"]["candidates"], rows["b"]["candidates"])
            self.assertEqual(rows["node"]["status"],"CANDIDATE")

    def test_interfaces_and_ports(self):
        for kind in ("NetworkInterface","NetworkEndpoint"):
            d = scenario(9)
            for i, item in enumerate(d["entities"]):
                item.update(type=kind,value=f"192.0.2.1:{80+i}")
            self.assertTrue(all(not r["candidates"] for r in resolve_entities(d)))

    def test_validity(self):
        self.assertEqual(self.status(),"STRONG")
        a = self.doc["assertions"][0]
        for field, value in (("clock","other"),("valid_to",stamp(1)),("valid_from",stamp(2))):
            old = a[field]
            a[field] = value
            self.assertEqual(self.status(),"UNRESOLVED")
            a[field] = old

    def test_decisions(self):
        d = dict(actor="analyst",assertion="a",reason="checked",time=stamp(4),action="confirm")
        self.doc["decisions"]=[d]
        self.assertEqual(self.status(),"EXACT")
        for action in ("reject","revoke","split"):
            d["action"]=action
            self.assertEqual(self.status(),"UNRESOLVED")
        self.doc["decisions"].append(d)
        with self.assertRaises(ValueError):
            self.status()

    def test_conflict(self):
        self.doc["assertions"].append(assertion("z","e1","other"))
        self.assertEqual(self.status(),"CONFLICTING")


class Graph(unittest.TestCase):
    def test_replay_and_permutation(self):
        for n in range(1,21):
            with self.subTest(n=n):
                card, result = demonstrate(n)
                validate_incident(json.loads(json.dumps(card)))
                self.assertEqual(result["result"],"PASS")
                data = scenario(n)
                before = deepcopy(data)
                a = build(data)
                self.assertEqual(before,data)
                for key in ("events","entities","detections","assertions"):
                    data[key].reverse()
                self.assertEqual(a,build(data))
                self.assertEqual(build(data,a),a)

    def test_unknown_overlap_and_ties(self):
        for field,value,kind in (("time",stamp(2),"SIMULTANEOUS"),("end",stamp(3),"OVERLAP_UNKNOWN"),
                                 ("clock","different","UNKNOWN"),("epsilon",90,"SIMULTANEOUS")):
            d = scenario(1)
            d["events"][0][field]=value
            self.assertEqual(reconstruct(d)["relations"][-1]["type"],kind)

    def test_cycle_in_local_sequence(self):
        d = scenario(11)
        for i,e in enumerate(d["events"]):
            e.update(sequence=2-i,stream="log")
        with self.assertRaises(ValueError):
            reconstruct(d)
        d["events"][1]["clock"]="other"
        self.assertTrue(any(r["basis"]=="local:log" for r in reconstruct(d)["relations"]))

    def test_foreign_relation(self):
        d = scenario(12)
        d["links"][0]["basis"]="other"
        with self.assertRaises(ValueError):
            reconstruct(d)

    def test_dependency_chain(self):
        d = scenario(14)
        d["evidence"] = [dict(id=f"x{i}",source="sensor",kind="feature",
                               parents=[f"x{i-1}" if i else "e1"]) for i in range(2000)]
        d["detections"][0].update(feature_bundle_ref="x1999",supporting_evidence=["x1","x1"])
        g = reconstruct(d)
        self.assertEqual(g["roots"],["e1","e2"])
        self.assertEqual(g["dependencies"]["d1"],["e1","x1","x1999"])
        for parent in ("x0","x1999","missing","e2"):
            d["evidence"][0]["parents"]=[parent]
            with self.assertRaises(ValueError):
                reconstruct(d)

    def test_duplicate_and_source(self):
        d = scenario(1)
        d["evidence"]=[dict(id="x",source="other",kind="feature",parents=["e1"])]
        with self.assertRaises(ValueError):
            reconstruct(d)
        d["evidence"]=[]
        d["events"].append(d["events"][0])
        with self.assertRaises(ValueError):
            reconstruct(d)

    def test_withdrawn_basis(self):
        d = scenario(4)
        d["detections"][0]["supporting_evidence"]=["f"]
        reconstruct(d)
        d["facts"][0]["revoked"]=True
        with self.assertRaises(ValueError):
            reconstruct(d)

    def test_artifacts(self):
        d = scenario(1)
        for e in d["events"]:
            e["raw_digest"]=sha256(e["id"].encode()).hexdigest()
        c = build(d)
        self.assertEqual(verify_evidence(c),"MISSING_SOURCE")
        self.assertEqual(verify_evidence(c,{"e1":b"e1"}),"PARTIALLY_VERIFIED")
        self.assertEqual(verify_evidence(c,{"e1":b"e1","e2":b"e2"}),"VERIFIED")
        self.assertEqual(verify_evidence(c,{"e1":b"e2"}),"INCONSISTENT")
        c["inputs"][0]["events"][0]["source"]="substitution"
        self.assertEqual(verify_evidence(c),"INCONSISTENT")

    def test_context_withdrawal(self):
        d = scenario(1)
        d["facts"][0]["kind"]="impact"
        c = build(d)
        self.assertEqual((c["severity"],c["priority"]),("HIGH","HIGH"))
        d["facts"][0]["revoked"]=True
        d["as_of"]=stamp(8)
        updated = build(d,c)
        self.assertEqual(updated["severity"],"UNKNOWN")
        self.assertEqual(updated["inputs"][0],c["inputs"][0])


class ReviewAndOutput(unittest.TestCase):
    def test_lifecycle(self):
        d = dict(actor="local",role="analyst",reason="manual",action="UNDER_REVIEW",time=stamp(6),
                 refs=["e1"],revision=1)
        c = build(scenario(14))
        for change in (dict(action="CONFIRMED"),dict(reason=" "),dict(time=stamp(3)),
                       dict(refs=["absent"]),dict(revision=2)):
            with self.assertRaises(ValueError):
                review(c,dict(d,**change))
        c = review(c,d)
        with self.assertRaises(ValueError):
            review(c,d)
        for i,action in enumerate(("CONFIRMED","RESOLVED","CLOSED","REOPENED","NEEDS_INFORMATION"),2):
            d.update(action=action,revision=i,time=stamp(5+i))
            if action in ("CONFIRMED","CLOSED","REOPENED"):
                with self.assertRaises(ValueError):
                    review(c,d)
            c = review(c,dict(d,role="lead"))
            validate_incident(c)
            if action=="CLOSED":
                with self.assertRaises(ValueError):
                    build(dict(scenario(1),case_id="S14",as_of=stamp(20)),c)
        c["history"][0]["role"]="bot"
        self.assertEqual(verify_evidence(c),"INCONSISTENT")

    def test_forgery(self):
        c = build(scenario(15))
        c["review_status"]="CONFIRMED"
        c.pop("digest")
        c["digest"]=digest(c)
        with self.assertRaises(ValueError):
            export(c,"html")

    def test_escaping_and_minimization(self):
        d = scenario(13)
        d["entities"][0]["value"]='SECRET<script>alert(1)</script>\u202e[go](https://bad.invalid)'
        c = build(d)
        for fmt in ("html","md"):
            out = export(c,fmt)
            for bad in ("<script>","\u202e","<a " if fmt=="html" else "[go]("):
                self.assertNotIn(bad,out)
            self.assertIn("S13",out)
        for mode in ("reduced","external"):
            for fmt in ("json","html","md"):
                self.assertNotIn("SECRET",export(c,fmt,mode))
        self.assertEqual(json.loads(export(c,"json")),c)
        self.assertEqual(c,build(d))

    def test_reject_unsafe_data(self):
        for path in ("../file","//host/file","file:stream"):
            with self.assertRaises(ValueError):
                local(path)
        with self.assertRaises(ValueError):
            unique([("a",1),("a",2)])
        for k,v in (("verified",True),("ground_truth","x"),("description","x"*513)):
            d = scenario(1)
            d["events"][0][k]=v
            with self.assertRaises(ValueError):
                build(d)

    def test_examples(self):
        Draft202012Validator.check_schema(SCHEMA)
        for n in (10,13,20):
            c,_ = demonstrate(n)
            for fmt in ("json","md","html"):
                path = Path("examples/incident_intelligence")/f"S{n}.{fmt}"
                self.assertEqual(path.read_text(encoding="utf8"),export(c,fmt)+"\n")
