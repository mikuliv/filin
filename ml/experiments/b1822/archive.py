"""Воспроизведение D1 и производные представления. Входы только для чтения."""

import json, os, hashlib, time, shutil
from pathlib import Path
import numpy as np
from ml.experiments.b1317.audit import ROOT, OUT, OLD, read, sha, check, save, rows
from ml.experiments.b1317.observations import CACHE, DATA, lab, vector
from ml.experiments.campaign_b812 import events
from tools.vnext.detection import DETECTORS
from tools.vnext.evidence import parse_time

DEST = ROOT.parent / "B1822"
DOC = OUT.parent / "b1822"
SPEC = read(DOC / "protocol.json")
SEED = SPEC["seed"]
REASONS = [
    "insufficient_telemetry",
    "low_hypothesis_margin",
    "excessive_prototype_distance",
    "detector_disagreement",
]


def reasons(available, margin, distance, conflict):
    return [
        k
        for k, yes in zip(
            REASONS,
            [
                not (set(available) & {"authentication_v1", "http_behavior_v1"}),
                margin < 0.12,
                distance is None or distance > 0.42,
                conflict,
            ],
        )
        if yes
    ]


def trace(x):
    o, e = x["obs"], x["events"]
    f = lab.build_feature_bundle(
        o, e, interaction_graph=lab.build_interaction_graph([o], [e])
    )
    s, ex = lab.detect(f)
    groups = {v["group_id"]: v["status"] for v in f["groups"]}
    a = s["abstention"]
    z = a["signals"]
    available = [k for k, v in groups.items() if v == "AVAILABLE"]
    why = reasons(
        available,
        z["hypothesis_margin"],
        z["nearest_distance"],
        z["detector_disagreement"],
    )
    if why != a["reasons"] or why != x["native"][2]:
        raise ValueError("abstention")
    components = [c.evaluate(f) for c in DETECTORS]
    winners = [
        [k for k, v in c["scores"].items() if v == max(c["scores"].values())]
        for c in components
    ]
    return dict(
        groups=groups,
        stages=s["stages"],
        signals=z,
        reasons=why,
        winners=winners,
        common=sorted(set.intersection(*map(set, winners))),
        component=[c["scores"] for c in components],
        hypotheses=s["hypotheses"],
        evidence=ex["evidence_items"],
        status=x["native"][1],
        context=x["state"],
        time=o["window"],
        clock="unverified",
        sources=o["telemetry_capability_refs"],
        quality=x["q"],
        refs=o["raw_evidence_refs"],
    )


def degrade(e, end, key):
    rng = np.random.default_rng([SEED, key])
    u = rng.random(len(e))
    masks = {str(p): u >= p / 100 for p in (5, 10, 25, 50)}
    for kind in ("http.request", "network.flow", "dns.query", "auth.attempt"):
        if any(t["event_type"] == kind for t in e):
            masks[kind] = [t["event_type"] != kind for t in e]
    out = {}
    for name, keep in masks.items():
        subset = [t for t, k in zip(e, keep) if k]
        out[name] = dict(
            indices=np.flatnonzero(keep).tolist(),
            v=vector(subset, end)[0] if subset else None,
        )
    return out


def lab_rows(result, pred):
    seen = set()
    for name, digest in sorted(result["cache"].items()):
        group = Path(name).stem
        if group in ("run000", "run001", "run015"):
            continue
        check(CACHE / name, digest)
        folder = DATA / group
        check(folder / "receipt.json", result["receipts"][group])
        for f, h in read(folder / "receipt.json")["files"].items():
            check(folder / "raw" / f, h)
        for x in read(CACHE / name):
            uid = x["obs"]["bundle_id"]
            if uid in seen or pred[uid]["group"] != group:
                raise ValueError("alignment")
            seen.add(uid)
            http = [
                parse_time(e["temporal"]["event_timestamp"])
                for e in x["events"]
                if e["event_type"] == "http.request"
            ]
            o = x["obs"]["window"]
            yield dict(
                id=uid,
                group=group,
                env=x["env"],
                family=x["family"],
                client=x["client"],
                slot=x["slot"],
                links=x["links"],
                v=x["v"],
                q=x["q"],
                y=0,
                duration=(
                    parse_time(o["end"]) - parse_time(o["start"])
                ).total_seconds(),
                gaps=[(b - a).total_seconds() for a, b in zip(http, http[1:])],
                trace=trace(x),
                loss=degrade(x["events"], o["end"], int(group[3:]) * 20 + x["slot"]),
            )


def simulated():
    for i, x in enumerate(v for v in rows() if v["phase"] == "holdout"):
        path = OLD / x["id"] / "data" / f"{i%20}.json"
        raw = lab._raw_ref(path, x["id"] + "/" + path.name, "jsonl")
        e = events(x, read(path), raw)
        yield dict(
            id=x["digest"],
            group=str(x["index"]),
            env=x["env"],
            family=x["family"],
            v=x["v"],
            q=x["q"],
            y=x["y"],
            loss=degrade(e, x["end"], 10000 + i),
        )


def generate():
    start = time.monotonic()
    if shutil.disk_usage(DEST).free < 52 * 1024**3:
        raise ValueError("reserve")
    result = read(OUT / "results.json")
    check(ROOT / "predictions.json", result["predictions"])
    pred = {x["id"]: x for x in read(ROOT / "predictions.json")}
    for name, items, n in [
        ("lab", lab_rows(result, pred), 2980),
        ("sim", simulated(), 960),
    ]:
        path = DEST / (name + ".jsonl")
        tag = path.with_suffix(".manifest")
        deps = {
            str(f): sha(f)
            for f in [
                Path(__file__),
                DOC / "protocol.json",
                OUT / "results.json",
                OUT.parent / "b812-lock.json",
            ]
        }
        if tag.exists():
            verified(name)
            continue
        tmp = path.with_suffix(".partial")
        count = 0
        with tmp.open("w", encoding="utf8", newline="\n") as f:
            for row in items:
                if pred[row["id"]]["y"] != row["y"]:
                    raise ValueError("truth")
                f.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
                count += 1
                if count % 200 == 0:
                    print(name, count, round(time.monotonic() - start), flush=True)
        if count != n:
            raise ValueError("size")
        tmp.replace(path)
        save(
            tag,
            dict(deps=deps, digest=sha(path), n=n, seconds=time.monotonic() - start),
        )


def verified(name):
    path = DEST / (name + ".jsonl")
    m = read(path.with_suffix(".manifest"))
    for k, v in m["deps"].items():
        check(Path(k), v)
    check(path, m["digest"])
    return path


if __name__ == "__main__":
    generate()
