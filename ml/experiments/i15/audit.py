"""I1. Сверка публичных входов без обращения к эталону."""

from collections import Counter, defaultdict
from datetime import datetime
import json, re
from zipfile import ZipFile
from ml.experiments.b2832 import leaf
from ml.experiments.b2832.leaf import RUNS, require, digest, PLAN, ROOT, Path
from ml.experiments.b2832.study import verify, encode

OUT = leaf.OUT.parent / "I15"
DOC = Path("docs/research/i15")
B = leaf.OUT / "locked"
C = OUT.parent / "C5Prime"
ZIP = C / "leaf-l15-c5prime.zip"
BH = "653c39e4a2abe7f4f19cc3325d5a4c84db36e0bed65b2fef9ad34f5f2694ae8d"
CH = "99aaf39e81058eb8084cb545db7c2499305c6ef13aca5a809205be2445366887"
METHODS = "D0 D1 D2 D3 D4 D5 R0 R2 R3 C5-R".split()


def read(p):
    return json.loads(p.read_bytes())


def stamp(s):
    return datetime.fromisoformat(s).timestamp()


def unique(seq):
    a = list(seq)
    require(len(a) == len(set(a)), "duplicate")
    return set(a)


def public(x):
    if isinstance(x, dict):
        for k, v in x.items():
            require(
                not re.search(
                    r"(^|_)(truth|label|task|user_id|expected|reference_answer|ground_truth|session_id|y)($|_)",
                    k,
                ),
                "label",
            )
            public(v)
    elif isinstance(x, list):
        for v in x:
            public(v)


def audit():
    verify(B, BH)
    require(digest(ZIP.read_bytes()) == CH, "C zip")
    require(
        set(read(B / "integrity.json"))
        == set(
            "protocol.json input_manifest.json observations_manifest.json exclusions.json environment.json results.json model_manifest.json decisions.jsonl".split()
        ),
        "B files",
    )
    inv = read(B / "input_manifest.json")
    require(
        read(B / "protocol.json") == PLAN
        and set(inv) == set(RUNS)
        and read(B / "model_manifest.json")["digests"] == PLAN["models"],
        "B schema",
    )
    obs = read(B / "observations_manifest.json")
    decisions = [json.loads(line) for line in (B / "decisions.jsonl").open()]
    require(len(unique(x["id"] for x in obs)) == 2078, "windows")
    public(obs)
    public(decisions)
    byrun = defaultdict(list)
    for o, d in zip(obs, decisions, strict=True):
        r = o["run"]
        require(
            o["id"] == d["id"] == "/".join([r, o["sensor"], o["kind"], o["slot"]])
            and r in RUNS
            and set(d["methods"]) == set(METHODS)
            and set(o["v"]) == set(PLAN["features"]),
            "B id",
        )
        require(
            all(
                set(v) == {"state", "score", "reasons"}
                and v["state"]
                in ("positive", "negative", "abstain", "inapplicable", "error")
                for v in d["methods"].values()
            ),
            "decision",
        )
        byrun[r].append((o, d["methods"]))
    data = {}
    with ZipFile(ZIP) as z:
        require(
            unique(z.namelist()) == {r + ".json" for r in (*RUNS, "manifest")},
            "zip files",
        )
        m = json.loads(z.read("manifest.json"))
        later = read(C / "after-gap/manifest.json")
        require(
            m["revision"] == "454153f1cf5f03c5ca5c38cc0298105fc9eb0cce"
            and m["lab_revision"] == PLAN["lab"]
            and set(m["files"]) == set(byrun) == set(RUNS)
            and m | {"revision": later["revision"]} == later,
            "revision",
        )
        for r in RUNS:
            raw = z.read(r + ".json")
            require(
                digest(raw) == m["files"][r]
                and raw == (C / "after-gap" / (r + ".json")).read_bytes(),
                "C hash",
            )
            x = json.loads(raw)
            public(x)
            a, l = leaf.load(r)
            require(
                a == inv[r]
                and x["run"] == r
                and x["pins"] == PLAN["runs"][r]
                and all(x[k] == a["source"][k] for k in ("start", "end")),
                "campaign",
            )
            normal = read(ROOT / "events" / ("vnormal" + r) / "events")
            sources = {}
            for e in normal:
                s = e["source"]
                off = e.get("record_offset")
                sources[digest(encode([r, s, off, e]).rstrip())] = dict(
                    source=s,
                    offset=off,
                    record_id=e.get("source_record_id"),
                    time=e.get("event_time"),
                    sha256=e["sha256"],
                )
            require(
                sources == x["sources"] and set(x["views"]) == set("ABCD"), "sources"
            )
            logs = {(k, v["offset"]): v for k, rows in l.items() for v in rows}
            for o, _ in byrun[r]:
                keys = unique(map(tuple, o["offsets"]))
                require(
                    keys
                    and all(
                        k.endswith(o["sensor"]) and k.startswith(("http", "conn"))
                        for k, _ in keys
                    ),
                    "sensor",
                )
                rows = [logs[k] for k in keys]
                require(
                    all(
                        abs(stamp(o["window"][k]) - t) < 2e-6
                        for k, t in [
                            ("start", min(y["ts"] for y in rows)),
                            ("end", max(y["ts"] + y.get("duration", 0) for y in rows)),
                        ]
                    ),
                    "window",
                )
            loc = {k: (v["source"], v["offset"]) for k, v in sources.items()}
            for mode, v in x["views"].items():
                ids = unique(y["id"] for y in v["events"])
                require(
                    ids
                    == set(v["sessions"])
                    == unique(k for group in v["connections"].values() for k in group)
                    == {k for k, t in loc.items() if t[0].startswith("http")},
                    "C ids",
                )
                for y in v["events"]:
                    h = logs[loc[y["id"]]]
                    u = y["connection"]
                    app = y["application_candidate"]
                    require(
                        y["id"] in v["connections"][u]
                        and logs[loc[u]]["uid"] == h["uid"]
                        and y["endpoint"] in v["endpoints"]
                        and y["status"] == h["status_code"]
                        and y["depth"] == h["trans_depth"]
                        and y["method"] == h["method"]
                        and y["order"] == "UNKNOWN",
                        "C link",
                    )
                    if app:
                        require(
                            mode in "BD" and leaf.key(logs[loc[app]]) == leaf.key(h),
                            "server",
                        )
                for claim in v["claims"]:
                    require(set(claim["refs"]) <= ids, "claims")
            data[r] = (a, logs, x["views"], loc, byrun[r])
    return data
