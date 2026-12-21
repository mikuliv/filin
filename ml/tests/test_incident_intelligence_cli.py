import json
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.incident_intelligence.demo import scenario, stamp


class Offline(unittest.TestCase):
    def test_roundtrip(self):
        def run(*args, expected=0):
            proc = subprocess.run([sys.executable,"-B","-m","tools.incident_intelligence",*args],
                                  capture_output=True,timeout=30)
            self.assertEqual(proc.returncode,expected,proc.stderr)
            return proc.stdout.strip()

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            data = scenario(13)
            raw = {}
            for e in data["events"]:
                payload = e["id"].encode()
                e["raw_digest"] = sha256(payload).hexdigest()
                raw[e["id"]] = payload.hex()
            src,card,assets = root/"input.json",root/"card.json",root/"raw.json"
            src.write_text(json.dumps(data))
            assets.write_text(json.dumps(raw))
            run("build",src,"-o",card)
            run("validate",card)
            self.assertEqual(run("verify",card,expected=3),b"MISSING_SOURCE")
            self.assertEqual(run("verify",card,"--artifacts",assets),b"VERIFIED")
            run("export",card,"-o",root/"card.html","--format","html")
            run("export",card,"-o",src,"--format","html",expected=2)
            self.assertEqual(json.loads(src.read_bytes()),data)
            decision = root/"decision.json"
            decision.write_text(json.dumps(dict(actor="demo",role="analyst",reason="manual",
                                                 time=stamp(6),revision=1,action="UNDER_REVIEW",refs=["e1"])))
            run("review",card,"--decision",decision,"-o",root/"next.json")
            run("validate",root/"next.json")
            assets.write_text(json.dumps({"e1":"ff"}))
            self.assertEqual(run("verify",card,"--artifacts",assets,expected=2),b"INCONSISTENT")
