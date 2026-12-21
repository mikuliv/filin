"""Проверки на изменённых копиях записей в памяти и временных файлах."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

from tools.incident_intelligence import export
from tools.incident_intelligence.demo import demonstrate, scenario, stamp, assertion
from tools.incident_intelligence.identity import digest
from tools.incident_intelligence.evidence import (
    bound_source,
    assess_claim,
    link_sessions,
    scoped_identity,
    temporal,
)
from tools.incident_intelligence.validation import (
    clock_study,
    claims,
    observations,
    pairs,
    population,
)


class Evidence(unittest.TestCase):
    def test_bytes(self):
        expected = sha256(b"record").hexdigest()
        self.assertEqual(bound_source(b"record", expected), "VERIFIED")
        self.assertEqual(bound_source(b"other", expected), "DIGEST_MISMATCH")
        self.assertEqual(bound_source(None, expected), "MISSING_SOURCE")
        self.assertEqual(bound_source(None, expected, accessible=False), "UNAVAILABLE")
        self.assertEqual(bound_source(b"record", None), "UNRESOLVED")

    def test_archive(self):
        from tools.incident_intelligence import leaf

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "events/vnormaloffice01"
            folder.mkdir(parents=True)
            data = b"[]"
            manifest = json.dumps(
                dict(
                    run="office01",
                    format="leaf-pilot/2",
                    category="normal",
                    hashes={"events": sha256(data).hexdigest()},
                )
            ).encode()
            seal = sha256(manifest).hexdigest()
            (folder / "seal").write_text(seal)
            (folder / "manifest").write_bytes(manifest)
            (folder / "events").write_bytes(data)
            with patch.dict(leaf.PINS["office01"], normal=seal):
                self.assertEqual(
                    leaf.package(root, "office01", "normal")[1]["events"], data
                )
                (folder / "events").write_bytes(b"[1]")
                with self.assertRaises(ValueError):
                    leaf.package(root, "office01", "normal")
            with self.assertRaises(KeyError):
                leaf.package(root, "office01", "reference")

    def test_projection(self):
        from tools.incident_intelligence.leaf import primary

        data = b'{"ts":0,"method":"GET","status_code":404}\n'
        rows = list(primary("http0", data * 2))
        self.assertEqual(rows[1][0], len(data))
        self.assertEqual(rows[1][1]["source_record_id"], sha256(data).hexdigest())
        self.assertEqual(rows[0][1]["payload"]["status_code"], 404)

    def test_modes(self):
        from tools.incident_intelligence.leaf import view

        addr = {
            "id.orig_h": "a",
            "id.orig_p": 1,
            "id.resp_h": "b",
            "id.resp_p": 2,
            "uid": "stream",
        }
        row = dict(
            addr,
            method="GET",
            uri="/",
            status_code=404,
            projected_status=404,
            trans_depth=1,
        )
        app = dict(peer="a", port=1, method="GET", path="/", status=404)
        rows = [("c", "conn0", 0, addr), ("h", "http0", 0, row), ("a", "app0", 0, app)]
        services = [dict(instance="i", observed=stamp(1), ips=["b"])]
        for mode in "ABCD":
            result = view("office01", rows, services, mode)
            self.assertEqual(result["summary"]["app_links"], int(mode in "BD"))
            self.assertEqual(bool(result["snapshots"]), mode in "CD")
            self.assertEqual(result["claims"][0]["status"], "supported")
            self.assertEqual(result["sessions"]["h"]["status"], "UNKNOWN")
        row["projected_status"] = 200
        self.assertEqual(
            view("office01", rows, services, "A")["claims"][0]["status"], "contradicted"
        )

    def test_claims(self):
        self.assertEqual(assess_claim("count", 2, 2, ["a"], coverage=True), "supported")
        self.assertEqual(assess_claim("count", 2, 1, ["a"]), "partially_supported")
        self.assertEqual(
            assess_claim("count", 2, 1, ["a"], coverage=True), "contradicted"
        )
        self.assertEqual(assess_claim("fact", True, True, []), "unsupported")
        self.assertEqual(assess_claim("absence", 0, 0, ["a"]), "unverifiable")
        self.assertEqual(assess_claim("fact", True, True, ["a"], revoked=True), "stale")
        self.assertEqual(len(claims()), 9)
        self.assertTrue(all(x["status"] == "unverifiable" for x in claims()))

    def test_limits(self):
        card, _ = demonstrate(13)
        for fmt in ("json", "md", "html"):
            self.assertIn("Контрольная сумма", export(card, fmt))

    def test_epochs(self):
        self.assertEqual(clock_study()["incorrect"], 0)
        a, b = scenario(11)["events"]
        proof = {digest(x): ("event", "epoch1") for x in (a, b)}
        self.assertEqual(temporal(a, b, proof), "PRECEDES")
        b["time"] = stamp(4)
        self.assertEqual(temporal(a, b, proof), "UNKNOWN")

    def test_revocation(self):
        doc, reg, _, _ = population("Host", 8, 8, 0, 1)
        old = scoped_identity(doc, reg)[0]
        self.assertEqual(old[0]["status"], "EXACT")
        reg[next(iter(reg))] = "revoked"
        revised, excluded = scoped_identity(doc, reg)
        self.assertEqual(revised[0]["status"], "UNRESOLVED")
        self.assertEqual(excluded["a0"], "REVOKED")
        self.assertEqual(old[0]["status"], "EXACT")
        doc["case_id"] = "other"
        self.assertTrue(
            all(x["status"] == "UNRESOLVED" for x in scoped_identity(doc, reg)[0])
        )

    def test_weak_links(self):
        doc = scenario(1)
        doc["assertions"] = [
            assertion("a", "e1", "B", "alias"),
            assertion("b", "e2", "B", "alias"),
        ]
        reg = {
            digest([doc["case_id"], doc["entities"][0], e, a]): "active"
            for e, a in zip(doc["events"], doc["assertions"])
        }
        rows, _ = scoped_identity(doc, reg)
        self.assertEqual(
            [x["status"] for x in rows if x["entity"] == "node"], ["CANDIDATE"] * 2
        )

    def test_margin_and_scope(self):
        doc, reg, _, _ = population("Account", 8, 8, 0, 1)
        a, e = doc["assertions"][0], doc["events"][0]
        e["epsilon"] = 121
        reg[digest([doc["case_id"], doc["entities"][0], e, a])] = "active"
        self.assertEqual(scoped_identity(doc, reg)[1]["a0"], "NOT_APPLICABLE")

    def test_shared_channel(self):
        events, truth = observations(4)
        links = link_sessions(events)
        self.assertEqual(links, link_sessions(events[::-1] + events[:1]))
        score = pairs({k: x["group"] for k, x in links.items()}, truth)
        self.assertGreater(score["counts"]["tp"], 0)
        self.assertEqual(score["counts"]["fp"], 0)
        self.assertFalse(any(x["status"] == "CONFIRMED" for x in links.values()))
        with self.assertRaises(ValueError):
            link_sessions(events + [dict(events[0], scope="other")])
        without_login = [e for e in events if e.get("boundary") != "login"]
        self.assertTrue(
            all(not x["group"] for x in link_sessions(without_login).values())
        )

    def test_missing_logout_and_next_login(self):
        events = [
            dict(id=str(i), connection="c", scope="app", depth=i,
                 boundary={1: "login", 6: "logout"}.get(i))
            for i in (1, 2, 5, 6)
        ]
        self.assertTrue(all(not v["group"] for v in link_sessions(events).values()))

    def test_token_conflict(self):
        a = dict(id="a", scope="app", account="u", session="s")
        b = dict(a, id="b", account="v")
        self.assertEqual(link_sessions([a])["a"]["status"], "UNKNOWN")
        self.assertEqual(
            link_sessions([a, b], {digest(a), digest(b)})["a"]["status"], "CONFLICTING"
        )
        b["scope"] = "new"
        result = link_sessions([a, b], {digest(a), digest(b)})
        self.assertNotEqual(result["a"]["group"], result["b"]["group"])
