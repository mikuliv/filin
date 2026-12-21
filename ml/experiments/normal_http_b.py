"""Парные опыты B2 и B3 на выделенном стенде. Сеть не нужна для verify."""
import io
import hashlib
import itertools
import json
import random
import statistics
import sys
import time
import uuid
from pathlib import Path

import joblib
import numpy as np
from threadpoolctl import threadpool_limits

from lab.vnext import labctl as lab
from ml.experiments import detection_b as b

REPORT = Path("docs/research/detection-b-http.json")
MODELS = {
    "logit": "351a1cb0df22523c7e17b2e29110826df9fd4b019160c45ae978a260bcba1c61",
    "short": "7be12db2e6235b4a9a3e9417bc8f10de6412c7a88f8fe5293f51788892b76fb1",
    "forest": "a83fd246391d2ba8844623836b02a6150c90dedd773ca204b3a2857aeaa0a134",
}
ROUTES = {"monitor": ["/status"]*8, "poll": ["/api/items"]*8,
          "browse": ["/", "/docs", "/api/items", "/status"]*2}
CLIENT = """
import http.client, json, sys, time
paths, delay, reuse = json.loads(sys.argv[1])
client = http.client.HTTPConnection("target-http", 8080, timeout=2)
for i, path in enumerate(paths):
    if i:
        time.sleep(delay/1000)
    client.request("GET", path)
    response = client.getresponse()
    response.read()
    if response.status != 200:
        raise RuntimeError(response.status)
    if not reuse:
        client.close()
client.close()
"""


def schedule(index, length=False):
    cells = list(itertools.product(ROUTES, (4, 8) if length else (20, 120), (False, True)))
    random.Random((4300 if length else 4200) + index).shuffle(cells)
    return cells


def load_models():
    reference = b.read(Path("docs/research/detection-b-results.json"))
    names = {c["config"]["method"]: c["config"]["names"] for c in reference["candidates"]}
    names["forest"] = names["logit"]
    models = {}
    for key, digest in MODELS.items():
        raw = (b.OUT / (key+".joblib")).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("unexpected B1 model " + key)
        model = joblib.load(io.BytesIO(raw))
        if list(model.classes_) != [0, 1] or model.n_features_in_ != len(names[key]):
            raise ValueError("B1 model contract")
        models[key] = model, names[key]
    return models


def predict(bundle, models):
    features = b.project(bundle)
    if sorted(features) != models["logit"][1]:
        raise ValueError("B1 feature order")
    estimates = {}
    for name, (model, fields) in models.items():
        vector = np.array([[features[k] for k in fields]], float)
        estimates[name] = float(model.predict_proba(vector)[0, 1])
    return estimates, b.native(bundle, [d.detector_id for d in b.DETECTORS])


def requests(cell):
    profile, factor, reuse = cell
    count, delay = (factor, 20) if factor in (4, 8) else (8, factor)
    return ROUTES[profile][:count], delay, reuse


def capture(path, cell, target, models):
    paths, delay, reuse = requests(cell)
    for part in ("capture", "zeek"):
        (path / part).mkdir(parents=True)
    metadata = dict(target_id="vnext-docker-target-http", network_scope="docker_internal",
                    instance_id=target, http_port=8080, host="target-http")
    b.save(path / "generator-result.json", {"target_capabilities": metadata})
    request = json.dumps([paths, delay, reuse])
    cap = lab._capture(["docker", "exec", lab.CONTAINERS["generator"], "python", "-c",
                        CLIENT, request], path / "capture/traffic.pcap")
    if not cap["closed"]:
        raise ValueError("capture incomplete")
    folder = path.relative_to(lab.ARTIFACT_ROOT).as_posix()
    lab.command(["docker", "exec", "-w", "/artifacts/"+folder+"/zeek", lab.CONTAINERS["zeek"],
                 "/usr/local/zeek/bin/zeek", "-C", "-r", "../capture/traffic.pcap", "LogAscii::use_json=T"])
    source, dest = [lab._container_ip(lab.CONTAINERS[k]) for k in ("generator", "target-http")]
    events, obs, raw = lab.normalize(path, source, dest, False)
    http = [e for e in events if e["event_type"] == "http.request"]
    flows = sum(e["event_type"] == "network.flow" for e in events)
    if (flows != (1 if reuse else len(paths)) or [e["payload"]["path"] for e in http] != paths
            or any(e["payload"]["status_code"] != 200 for e in http)
            or raw["pcap"]["sha256"] != cap["pcap_sha256"]):
        raise ValueError("unexpected HTTP trace " + folder)
    envelope, _ = lab.SessionFeatureAdapter().extract_window(path / "zeek", path.name, 0, window_duration_seconds=1.0)
    graph = lab.build_interaction_graph([obs], [events])
    bundle = lab.build_feature_bundle(obs, events, legacy_values=list(envelope["features"].values()),
                                      interaction_graph=graph)
    estimates, native = predict(bundle, models)
    for name, data in (("capture", cap), ("events", events), ("observation", obs), ("features", bundle)):
        b.save(path / (name+".json"), data)
    times = [lab.parse_time(e["temporal"]["event_timestamp"]) for e in http]
    intervals = [(v-u).total_seconds()*1000 for u, v in zip(times, times[1:])]
    return dict(cell=list(cell), pcap=cap["pcap_sha256"], logs=[r["sha256"] for r in raw["logs"]],
                bundle=bundle["canonical_digest"], http=len(http), flows=flows, intervals=intervals,
                estimates=estimates, native=native)


def collect(index, models, length=False):
    containers = lab.command(["docker", "ps", "-a", "--format", "{{.Names}}"], capture=True)
    networks = lab.command(["docker", "network", "ls", "--format", "{{.Name}}"], capture=True)
    if set(containers.splitlines()) & set(lab.CONTAINERS.values()) or lab.NETWORK in networks.splitlines():
        raise RuntimeError("laboratory already in use")
    lab.ARTIFACT_ROOT.mkdir(parents=True)
    (lab.ARTIFACT_ROOT / "target").mkdir()
    try:
        lab.compose("up", "--no-build", "--pull", "never", "-d")
        if lab.command(["docker", "network", "inspect", lab.NETWORK, "--format",
                        "{{.Internal}}"], capture=True).strip() != "true":
            raise RuntimeError("external connectivity")
        time.sleep(1)
        target = lab.command(["docker", "inspect", "-f", "{{.Id}}",
                              lab.CONTAINERS["target-http"]], capture=True).strip()
        rows = []
        for i, cell in enumerate(schedule(index, length)):
            path = lab.ARTIFACT_ROOT / f"case-{i:02d}"
            row = capture(path, cell, target, models)
            rows.append(row)
            b.save(path / "result.json", row)
        return dict(target=target, rows=rows, images=lab._image_ids())
    finally:
        lab.compose("down")


def summarize(groups, length=False):
    if len(groups) != 3 or len({g["target"] for g in groups}) != 3:
        raise ValueError("need three separate targets")
    rows = []
    for i, group in enumerate(groups):
        if [tuple(r["cell"]) for r in group["rows"]] != schedule(i, length):
            raise ValueError("unbalanced schedule")
        rows.extend(group["rows"])
    for field in ("pcap", "bundle"):
        if len(set(r[field] for r in rows)) != len(rows):
            raise ValueError("duplicate " + field)
    for r in rows:
        n = len(requests(r["cell"])[0])
        if (not np.isfinite(r["intervals"]).all() or min(r["intervals"], default=-1) < 0
                or r["http"] != n or r["flows"] != (1 if r["cell"][2] else n)
                or len(r["intervals"]) != n-1 or set(r["estimates"]) != set(MODELS)
                or r["native"][1] not in (-1, 0, 1)):
            raise ValueError("incomplete cell")
        b.probability(list(r["estimates"].values()))
    result = {}
    for name in [*MODELS, "filin"]:
        def decision(r):
            return r["native"][1] if name == "filin" else int(r["estimates"][name] >= .5)

        pairs = {}
        for axis, title in ((1, "eight_minus_four" if length else "slow_minus_fast"), (2, "reuse_minus_fresh")):
            diffs = []
            for group in groups:
                lookup = {tuple(r["cell"]): int(decision(r) == 1) for r in group["rows"]}
                local = []
                for key, value in lookup.items():
                    if key[axis] == ((8 if length else 120) if axis == 1 else True):
                        other = list(key)
                        other[axis] = (4 if length else 20) if axis == 1 else False
                        local.append(value-lookup[tuple(other)])
                diffs.append(local)
            effects = [sum(v)/len(v) for v in diffs]
            pairs[title] = dict(effects=effects, flips=sum(abs(x) for v in diffs for x in v),
                                signal=min(effects) >= .2 or max(effects) <= -.2)
        accepted = [r for r in rows if decision(r) != -1 and
                    (name == "filin" or max(r["estimates"][name], 1-r["estimates"][name]) >= .8)]
        result[name] = dict(alarms=sum(decision(r) == 1 for r in rows), accepted=len(accepted),
                            selective_errors=sum(decision(r) == 1 for r in accepted), pairs=pairs,
                            by_profile={k: sum(decision(r) == 1 for r in rows if r["cell"][0] == k)
                                        for k in ROUTES})
    result["median_interval_ms"] = {str(d): statistics.median(
        v for r in rows if r["cell"][1] == d for v in r["intervals"]) for d in ((4, 8) if length else (20, 120))}
    return result


def replay(root, data):
    """Повторная проверка от файлов захвата и строк Zeek до прогнозов B1."""
    models = load_models()
    model, names = models["logit"]
    vectors = []
    for i, group in enumerate(data["groups"]):
        for j, row in enumerate(group["rows"]):
            path = root / str(i) / f"case-{j:02d}"
            cap = b.read(path / "capture.json")
            if (not cap["closed"] or cap["pcap_sha256"] != row["pcap"]
                    or b.sha(path / "capture/traffic.pcap") != row["pcap"]):
                raise ValueError("PCAP mismatch")
            events = b.read(path / "events.json")
            obs = b.read(path / "observation.json")
            b.validate_observation_bundle(obs, events=events)
            logs = {}
            for name in ("conn.log", "http.log"):
                source = path / "zeek" / name
                logs[name] = (b.sha(source), lab.parse_zeek_log(source))
            if [entry[0] for entry in logs.values()] != row["logs"]:
                raise ValueError("Zeek file mismatch")
            for event in events:
                prov = event["provenance"]
                ref = prov["raw_evidence"]
                digest, records = logs[event["source"]["source_component"]]
                offset = ref["record_offset"]
                if (not 0 <= offset < len(records) or ref["sha256"] != digest
                        or b.canonical_digest(records[offset]) != prov["transformation_chain"][0]["output_digest"]):
                    raise ValueError("Zeek record mismatch")
            http = [e for e in events if e["event_type"] == "http.request"]
            if ([e["payload"]["path"] for e in http] != requests(row["cell"])[0]
                    or any(e["payload"]["status_code"] != 200 for e in http)
                    or sum(e["event_type"] == "network.flow" for e in events) != row["flows"]):
                raise ValueError("request mismatch")
            times = [lab.parse_time(e["temporal"]["event_timestamp"]) for e in http]
            if [(v-u).total_seconds()*1000 for u, v in zip(times, times[1:])] != row["intervals"]:
                raise ValueError("interval mismatch")
            graph = lab.build_interaction_graph([obs], [events])
            envelope, _ = lab.SessionFeatureAdapter().extract_window(path / "zeek", path.name, 0, window_duration_seconds=1.0)
            bundle = lab.build_feature_bundle(obs, events, legacy_values=list(envelope["features"].values()),
                                              interaction_graph=graph)
            if bundle["canonical_digest"] != row["bundle"] or bundle != b.read(path / "features.json"):
                raise ValueError("feature mismatch")
            features = b.project(bundle)
            vectors.append([features[k] for k in names])
            scores, native = predict(bundle, models)
            if not b.compare(row["estimates"], scores) or not b.compare(row["native"], native):
                raise ValueError("prediction mismatch")

    # The balanced design gives equal weight to all matched pairs.
    x = np.asarray(vectors, float)
    contributions = model[0].transform(x) * model[-1].coef_[0]
    np.testing.assert_allclose(contributions.sum(axis=1) + model[-1].intercept_[0],
                               model.decision_function(x), atol=1e-10)
    factor = np.array([r["cell"][1] for g in data["groups"] for r in g["rows"]])
    delta = (contributions[factor == factor.max()].mean(axis=0)
             - contributions[factor == factor.min()].mean(axis=0))
    return dict(mean=dict(zip(names, contributions.mean(axis=0))),
                high_minus_low=dict(zip(names, delta)), logit_difference=float(delta.sum()))


def main():
    length = "--length" in sys.argv
    if length:
        sys.argv.remove("--length")
    report = REPORT.with_name("detection-b-length.json") if length else REPORT
    if sys.argv[1:] == ["verify"] or (len(sys.argv) == 3 and sys.argv[1] == "replay"):
        data = b.read(report)
        if data["models"] != MODELS or data["summary"] != summarize(data["groups"], length):
            raise ValueError("inconsistent results")
        if sys.argv[1] == "replay":
            print(json.dumps(replay(Path(sys.argv[2]), data), allow_nan=False))
        return
    if sys.argv[1:] != ["collect"]:
        raise SystemExit("use collect, verify or replay DIRECTORY")
    models = load_models()
    root = lab.ARTIFACT_ROOT / "normal-http" / uuid.uuid4().hex
    print(root, flush=True)
    groups = []
    previous = lab.ARTIFACT_ROOT
    try:
        for i in range(3):
            lab.ARTIFACT_ROOT = root / str(i)
            groups.append(collect(i, models, length))
            b.save(root / f"group-{i}.json", groups[-1])
    finally:
        lab.ARTIFACT_ROOT = previous
    result = dict(groups=groups, models=MODELS, summary=summarize(groups, length),
                  revision=lab.command(["git", "rev-parse", "HEAD"], capture=True).strip())
    b.save(root / "results.json", result)
    print(json.dumps(result["summary"]))


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        main()
