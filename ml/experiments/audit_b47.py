"""Реестр окон и проверка пересечений. Метаданные не входят в признаки."""
from collections import Counter
import sys
from pathlib import Path

import numpy as np
from threadpoolctl import threadpool_limits

from ml.experiments import campaign_b47 as c
from ml.experiments.normal_http_b import b, lab, REPORT

OLD = ["c26271bf65c34095b0502cfadfad4deb", "ba0bbafdf06a492e9316352eb9e28f91"]


def record(source, split, group, session, generator, family, config, events, bundle, pcap, label, **extra):
    result, _ = lab.detect(bundle)
    active = [g["group_id"] for g in bundle["groups"] if g["status"] == "AVAILABLE"]
    times = [lab.parse_time(e["temporal"]["event_timestamp"]) for e in events]
    start, end = min(times), max(times)
    score = max((h["support_score"] for h in result["hypotheses"]
                 if h["taxonomy_node_id"].startswith("malicious.")), default=0.)
    state = result["stages"]["suspiciousness"]
    reject = result["abstention"]["abstained"] or state == "insufficient_evidence"
    return dict(source=source, split=split, group=group, session=session, generator=generator,
                family=family, config=config, start=start.isoformat(), end=end.isoformat(),
                duration=(end-start).total_seconds(), types=dict(Counter(e["event_type"] for e in events)),
                events=events, active=active, x=b.project(bundle), pcap=pcap, y=label,
                native=[score, -1 if reject else int(state == "suspicious")],
                refusal=result["abstention"], detectors=[[d["decision"], d["score"]] for d in result["detector_outputs"]],
                bundle=bundle["canonical_digest"], **extra)


def history():
    data = b.read(Path("docs/research/detection-b-results.json"))
    b.verify(data)
    saved = b.read(b.OUT/"windows.json")
    rows = []
    for (key, path), old in zip(b.cases(b.ROOT), saved, strict=True):
        m = b.read(path/"manifest.json")
        obs = b.read(path/"observation-bundle.json")
        ev = b.read(path/"normalized-events.json")
        f = b.read(path/"feature-bundle.json")
        g = next(g for g in f["groups"] if g["group_id"] == b.NET)
        bundle = lab.build_feature_bundle(obs, ev, legacy_values=[g["values"][k] for k in g["ordered_feature_names"]],
                                         interaction_graph=lab.build_interaction_graph([obs], [ev]))
        if (b.sha(path/"manifest.json") != old["source"] or b.sha(path/"capture/traffic.pcap") != old["pcap"]
                or bundle["canonical_digest"] != old["bundle"] or not b.compare(old["x"], b.project(bundle))):
            raise ValueError("B1 mismatch")
        rows.append(record("B1", old["split"], key, m["run_id"], m["generator_family"], m["scenario"],
                           b.canonical_digest(m["container_image_ids"]), ev, bundle, old["pcap"], old["y"],
                           target=m["target_capabilities"]["instance_id"], manifest=old["source"]))
    near = neighbors(rows)
    np.testing.assert_allclose([r["rms"] for r in near], data["nearest_rms"])
    for k, directory in enumerate(OLD):
        origin = "B"+str(k+2)
        report = b.read(REPORT if not k else REPORT.with_name("detection-b-length.json"))
        for i, group in enumerate(report["groups"]):
            for j, r in enumerate(group["rows"]):
                path = b.ROOT.parent/"normal-http"/directory/str(i)/f"case-{j:02d}"
                bundle = b.read(path/"features.json")
                if bundle["canonical_digest"] != r["bundle"] or b.sha(path/"capture/traffic.pcap") != r["pcap"]:
                    raise ValueError("B2/B3 mismatch")
                rows.append(record(origin, "development", origin+str(i), f"{origin}/{i}/{j}",
                                   "http.client", r["cell"][0], b.canonical_digest(group["images"]),
                                   b.read(path/"events.json"), bundle, r["pcap"], 0, target=group["target"],
                                   cell=r["cell"], estimates=r["estimates"]))
    return rows, near


def neighbors(rows):
    train = [r for r in rows if r["split"] == "train"]
    test = [r for r in rows if r["split"] == "test"]
    _, x = b.columns(train+test)
    z = b.transformer().fit(x[:len(train)]).transform(x)
    dist = np.sqrt(np.mean((z[len(train):, None]-z[None, :len(train)])**2, axis=2))
    return [dict(query=r["session"], nearest=train[v.argmin()]["session"], rms=float(v.min()),
                 same_family=r["family"] == train[v.argmin()]["family"]) for r, v in zip(test, dist)]


def collect(phase):
    rows = []
    for item in c.plan(phase):
        path = c.verify_group(c.ROOT/item["id"], item)
        meta = b.read(path/"metadata.json")
        for i, cell in enumerate(item["cells"]):
            case = path/str(i)
            events = b.read(case/"events.json")
            rows.append(record("B4", phase, item["id"], item["id"]+"/"+str(i), "http.client",
                               cell[0], item["env"], events, b.read(case/"features.json"),
                               b.sha(case/"capture/traffic.pcap"), 0, target=meta["target"]["instance_id"],
                               cell=cell, images=meta["info"]["images"]))
    return rows


def check(rows):
    for field in ("pcap", "session", "bundle"):
        if len({r[field] for r in rows}) != len(rows):
            raise ValueError("duplicate "+field)
    owners, evidence, groups = {}, set(), {}
    for r in rows:
        if (owners.setdefault(r["target"], r["group"]) != r["group"]
                or groups.setdefault(r["group"], r["split"]) != r["split"]):
            raise ValueError("cluster overlap")
        for e in r["events"]:
            ref = e["provenance"]["raw_evidence"]
            k = ref["sha256"], ref["record_offset"]
            if k in evidence:
                raise ValueError("duplicate raw event")
            evidence.add(k)
    ordered = sorted(rows, key=lambda r: r["start"])
    overlaps = [[r["session"], t["session"]] for i, r in enumerate(ordered)
                for t in ordered[i+1:] if t["start"] <= r["end"]]
    if any(r["start"] > r["end"] for r in rows):
        raise ValueError("negative duration")
    return dict(n=len(rows), groups=len(groups), targets=len(owners), raw=len(evidence),
                overlaps=overlaps, vectors=len({b.canonical_digest(r["x"]) for r in rows}),
                generators=dict(Counter(r["generator"] for r in rows)),
                configurations=dict(Counter(str(r["config"]) for r in rows)))


def inventory(rows):
    for r in rows:
        entry = {k: v for k, v in r.items() if k not in ("events", "x", "images")}
        entry.update(event_digest=b.canonical_digest([e["canonical_digest"] for e in r["events"]]),
                     missing=[k for k, v in r["x"].items() if v is None])
        yield entry


def prepare():
    rows, near = history()
    print(check(rows), sum(r["rms"] < .1 for r in near), flush=True)
    b.save(c.ROOT/"history.json", rows)
    b.save(c.ROOT/"neighbors.json", near)


def main():
    if sys.argv[1:] == ["history"]:
        prepare()
        return
    if sys.argv[1:] != ["main"]:
        raise SystemExit("use history or main")
    rows = b.read(c.ROOT/"history.json")
    for p in c.PHASES[:-1]:
        rows.extend(collect(p))
    print(check(rows))
    b.save(c.ROOT/"development.json", rows)
    b.save(c.ROOT/"inventory.json", list(inventory(rows)))


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        main()
