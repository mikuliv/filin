"""Внутреннее сравнение B1 на закрытых окнах. Запуск из корня репозитория."""
import hashlib
import json
import platform
import math
import subprocess
import sys
import time
from pathlib import Path

import joblib
import numpy as np
import psutil
import sklearn
from sklearn import metrics
from sklearn.ensemble import GradientBoostingClassifier, IsolationForest, RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.neighbors import KNeighborsClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.tree import DecisionTreeClassifier
from threadpoolctl import threadpool_limits

from tools.vnext.contracts import canonical_digest
from tools.vnext.detection import DETECTORS, detect
from tools.vnext.features import build_feature_bundle, validate_feature_bundle
from tools.vnext.graph import build_interaction_graph
from tools.vnext.telemetry import validate_observation_bundle

ROOT = Path(".filin-engineering/vnext/docker-runs/runs")
OUT = Path(".filin-engineering/detection-b")
SPLITS = dict(zip("a42bda26 40d8a622 95ffa069 1a317454 782a14f6 1780d8b8".split(),
                  "train train dev calibration test test".split()))
UNKNOWN = "scenario_web_path_enumeration"
NET, TEMP, AUTH, HTTP, DNS, CTX, GRAPH = (
    "legacy_network_v2", "temporal_v1", "authentication_v1", "http_behavior_v1",
    "dns_v1", "network_context_v1", "interaction_graph_v1")
SEED = 42


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                              separators=(",", ":")) + "\n", encoding="utf8", newline="\n")
    tmp.replace(path)


def cases(root):
    selected, targets = [], {}
    for key, split in SPLITS.items():
        paths = sorted(root.glob(f"*-{key}/*/manifest.json"))
        if len(paths) != 11 or len({read(p)["scenario"] for p in paths}) != 11:
            raise ValueError("incomplete matrix " + key)
        for p in paths:
            m = read(p)
            target = m["target_capabilities"]["instance_id"]
            if not target or targets.setdefault(target, key) != key:
                raise ValueError("shared instance")
            if split == "test" or m["scenario"] != UNKNOWN:
                selected.append((key, p.parent))
    for p in sorted(root.glob("mw-*/*/manifest.json")):
        m = read(p)
        key = targets.get(m["target_capabilities"].get("instance_id"))
        if SPLITS.get(key) == "test" and m["scenario"] == "scenario_approved_scanner":
            selected.append((key, p.parent))
    return selected


def project(bundle):
    validate_feature_bundle(bundle)
    result = {}
    for group in bundle["groups"]:
        for name in group["ordered_feature_names"]:
            value = group["values"].get(name) if group["status"] == "AVAILABLE" else None
            if value is not None and (type(value) not in (int, float) or not np.isfinite(value)):
                raise ValueError("invalid numeric feature")
            result[group["group_id"] + "." + name] = value
    return result


def native(bundle, ids):
    result, _ = detect(bundle, {"detector_ids": ids})
    score = max((h["support_score"] for h in result["hypotheses"]
                 if h["taxonomy_node_id"].startswith("malicious.")), default=0.)
    state = result["stages"]["suspiciousness"]
    reject = result["abstention"]["abstained"] or state == "insufficient_evidence"
    return [score, -1 if reject else int(state == "suspicious"), result["abstention"]["reasons"]]


def extract(key, path):
    m = read(path / "manifest.json")
    truth = path / "sealed-ground-truth.json"
    label = read(truth)
    obs = read(path / "observation-bundle.json")
    events = read(path / "normalized-events.json")
    original = read(path / "feature-bundle.json")
    validate_observation_bundle(obs, events=events)
    validate_feature_bundle(original)
    if (m["run_id"] != path.relative_to(ROOT).as_posix()
            or sha(truth) != m["sealed_ground_truth"]["sha256"]
            or label["scenario_id"] != m["scenario"]
            or not label["taxonomy_node_id"].startswith(("benign.", "malicious."))
            or m["observation_bundle_digest"] != obs["canonical_digest"]
            or m["feature_bundle_digest"] != original["canonical_digest"]
            or original["observation_ref"]["canonical_digest"] != obs["canonical_digest"]
            or sha(path / "capture/traffic.pcap") != m["pcap_sha256"]):
        raise ValueError("source mismatch " + str(path))
    for event in events:
        ref = event["provenance"]["raw_evidence"]
        source = (ROOT.parent / ref["locator"]).resolve()
        if not source.is_relative_to(path.resolve()) or sha(source) != ref["sha256"]:
            raise ValueError("input evidence mismatch")
    for name, digest in m["zeek_log_digests"].items():
        if sha(path / "zeek" / name) != digest:
            raise ValueError("Zeek checksum")
    legacy = next(g for g in original["groups"] if g["group_id"] == NET)
    values = [legacy["values"][name] for name in legacy["ordered_feature_names"]]
    start = time.perf_counter_ns()
    graph = build_interaction_graph([obs], [events])
    bundle = build_feature_bundle(obs, events, legacy_values=values, interaction_graph=graph)
    elapsed = time.perf_counter_ns() - start
    ids = [d.detector_id for d in DETECTORS]
    raw, latency = {}, {}
    for name, detectors in zip(("heuristic", "prototype", "filin"), [[ids[0]], [ids[1]], ids]):
        start = time.perf_counter_ns()
        raw[name] = native(bundle, detectors)
        latency[name] = time.perf_counter_ns() - start
    return dict(group=key, split=SPLITS[key], scenario=m["scenario"], family=m["generator_family"],
                y=int(label["taxonomy_node_id"].startswith("malicious.")), source=sha(path / "manifest.json"),
                pcap=m["pcap_sha256"], observation=obs["canonical_digest"], bundle=bundle["canonical_digest"],
                events=[e["canonical_digest"] for e in events], x=project(bundle), raw=raw,
                latency=latency, extraction_ns=elapsed)


def check(rows):
    seen = set()
    for r in rows:
        if (r["group"] not in SPLITS or not r["events"]
                or not all(k.partition(".")[0] in {NET, TEMP, AUTH, HTTP, DNS, CTX, GRAPH}
                           and k.partition(".")[2] not in {"scenario_id", "label", "y", "ground_truth"}
                           for k in r["x"])):
            raise ValueError("invalid input")
        if (SPLITS.get(r["group"]) != r["split"] or r["y"] not in (0, 1)
                or (r["scenario"] == UNKNOWN and r["split"] != "test")):
            raise ValueError("split or label violation")
        for digest in (r["observation"], r["pcap"], *r["events"]):
            if digest in seen:
                raise ValueError("duplicate source")
            seen.add(digest)


def prepare():
    rows = [extract(key, path) for key, path in cases(ROOT)]
    check(rows)
    if len(set(canonical_digest(r["x"]) for r in rows)) != len(rows):
        raise ValueError("duplicate feature vector")
    return rows


def probability(p):
    p = np.asarray(p, float)
    if not np.isfinite(p).all() or np.any((p < 0) | (p > 1)):
        raise ValueError("invalid probability")
    return p


def classify(y, scores, decision):
    y, scores, d = np.asarray(y), np.asarray(scores), np.asarray(decision)
    if (not len(y) or y.shape != scores.shape or d.shape != y.shape or not np.isfinite(scores).all()
            or not set(y) <= {0, 1} or not set(d) <= {-1, 0, 1}):
        raise ValueError("invalid trial")
    alarm = (d == 1).astype(int)
    accepted = d != -1
    tn, fp, fn, tp = map(int, metrics.confusion_matrix(y, alarm, labels=[0, 1]).ravel())
    both = len(set(y)) == 2
    return dict(n=len(y), confusion=[tn, fp, fn, tp], accuracy=float(np.mean(y == alarm)),
                balanced=metrics.balanced_accuracy_score(y, alarm) if both else None,
                precision=tp/(tp+fp) if tp+fp else None, recall=tp/(tp+fn) if tp+fn else None,
                specificity=tn/(tn+fp) if tn+fp else None, fpr=fp/(tn+fp) if tn+fp else None,
                fnr=fn/(tp+fn) if tp+fn else None, false_per_100=100*fp/len(y),
                f1=metrics.f1_score(y, alarm, average="macro", labels=[0, 1], zero_division=0),
                weighted=metrics.f1_score(y, alarm, average="weighted", zero_division=0),
                micro=float(np.mean(y == alarm)), mcc=metrics.matthews_corrcoef(y, alarm) if both else None,
                roc=metrics.roc_auc_score(y, scores) if both else None,
                ap=metrics.average_precision_score(y, scores) if both else None,
                coverage=float(accepted.mean()),
                risk=float(np.mean(d[accepted] != y[accepted])) if accepted.any() else None)


def calibration(y, p, unknown):
    p = probability(p)
    confidence = np.maximum(p, 1-p)
    pred = (p >= .5).astype(int)
    bins, curve = [], []
    for i in range(5):
        ix = np.minimum((5*p).astype(int), 4) == i
        if ix.any():
            bins.append([i, int(ix.sum()), float(p[ix].mean()), float(y[ix].mean())])
    for cutoff in (.5, .7, .8, .9, .95):
        take = confidence >= cutoff
        item = classify(y, p, np.where(take, pred, -1))
        item.update(cutoff=cutoff, false_accept=float(take[unknown].mean()) if unknown.any() else None,
                    known_reject=float((~take[~unknown]).mean()) if (~unknown).any() else None,
                    correct_rejected=int(((pred == y) & ~take).sum()))
        curve.append(item)
    return dict(brier=metrics.brier_score_loss(y, p), nll=metrics.log_loss(y, p, labels=[0, 1]),
                ece=sum(n*abs(a-b) for _, n, a, b in bins)/len(y), bins=bins, curve=curve,
                correct=confidence[pred == y].tolist(), errors=confidence[pred != y].tolist())


def transformer():
    return make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler())


def columns(rows):
    names = sorted(rows[0]["x"])
    if any(sorted(r["x"]) != names for r in rows):
        raise ValueError("incompatible columns")
    return names, np.array([[r["x"][k] for k in names] for r in rows], float)


def ablations(train, y, names):
    groups = np.array([n.split(".")[0] for n in names])
    z = transformer().fit_transform(train)
    relevance = np.abs(z.T @ (y-y.mean())) / (len(y)*y.std())
    masks = {"full": np.ones(len(names), bool), "short": np.isin(np.arange(len(names)),
             np.argsort(-relevance, kind="stable")[:8])}
    stats = {}
    for g in sorted(set(groups)):
        ix = groups == g
        masks[g] = ix
        masks["without_" + g] = ~ix
        block = z[:, ix]
        stats[g] = dict(width=int(ix.sum()), missing=float(np.isnan(train[:, ix]).mean()),
                        constant=int((block.std(0) < 1e-10).sum()),
                        correlated=int(np.triu(abs(block.T @ block/len(y)) >= .95, 1).sum()),
                        max_abs_r=float(relevance[ix].max()))
    for label, extra in {"time": [TEMP], "behavior": [AUTH, HTTP, DNS],
                         "context": [CTX], "graph": [GRAPH]}.items():
        masks["network_" + label] = np.isin(groups, [NET, *extra])
    return masks, stats


def make_methods():
    return {"logit": LogisticRegression(max_iter=2000, random_state=SEED),
            "tree": DecisionTreeClassifier(max_depth=3, random_state=SEED),
            "forest": RandomForestClassifier(n_estimators=100, max_depth=4, random_state=SEED, n_jobs=1),
            "knn": KNeighborsClassifier(n_neighbors=3),
            "boost": GradientBoostingClassifier(n_estimators=30, max_depth=2, random_state=SEED)}


def describe_time(ns):
    p = np.percentile(ns, [50, 95, 99])/1e6
    return {"ms": p.tolist(), "per_second": float(1e9/np.mean(ns))}


def fit_model(model, x, y, target, name, out):
    start = time.perf_counter_ns()
    estimator = make_pipeline(transformer(), model).fit(x, y)
    fit = time.perf_counter_ns()-start
    path = out / (name + ".joblib")
    joblib.dump(estimator, path)
    # Загружается только собственный файл, созданный текущим процессом.
    restored = joblib.load(path)
    pred = estimator.predict_proba(target)[:, 1]
    np.testing.assert_allclose(restored.predict_proba(target)[:, 1], pred, atol=1e-9, rtol=0)
    times = []
    for row in target:
        start = time.perf_counter_ns()
        estimator.predict_proba(row[None, :])
        times.append(time.perf_counter_ns()-start)
    return pred, dict(fit_ms=fit/1e6, size=path.stat().st_size, **describe_time(times)), estimator


def anomaly(x, target, method):
    # Норма — единственная доступная выборка для оценивания масштаба и порога.
    start = time.perf_counter_ns()
    imputer = SimpleImputer(strategy="median", keep_empty_features=True).fit(x)
    normal = imputer.transform(x)
    if method == "mad":
        center = np.median(normal, axis=0)
        scale = np.median(abs(normal-center), axis=0)*1.4826
        valid = scale > 1e-10
        if not valid.any():
            raise ValueError("no variable normal coordinates")

        def score(data):
            return np.median(abs(data[:, valid]-center[valid])/scale[valid], axis=1)
    else:
        forest = IsolationForest(n_estimators=100, random_state=SEED, n_jobs=1).fit(normal)

        def score(data):
            return -forest.score_samples(data)
    threshold = float(np.quantile(score(normal), .95))
    fit = time.perf_counter_ns()-start
    times, scores = [], []
    for row in target:
        start = time.perf_counter_ns()
        scores.append(score(imputer.transform(row[None, :]))[0])
        times.append(time.perf_counter_ns()-start)
    return np.array(scores), threshold, dict(fit_ms=fit/1e6, **describe_time(times))


def development(rows):
    names, x = columns(rows)
    y = np.array([r["y"] for r in rows])
    tr, dev = [np.array([r["split"] == part for r in rows]) for part in ("train", "dev")]
    masks, stats = ablations(x[tr], y[tr], names)
    results = {}
    for key, mask in masks.items():
        if not np.isfinite(x[tr][:, mask]).any():
            results[key] = None
            continue
        model = make_pipeline(transformer(), make_methods()["logit"])
        model.fit(x[tr][:, mask], y[tr])
        p = model.predict_proba(x[dev][:, mask])[:, 1]
        results[key] = {"scores": p.tolist(), **classify(y[dev], p, (p >= .5).astype(int))}
    return dict(ablation=results, stats=stats, short=np.array(names)[masks["short"]].tolist())


def calibrate(cal, y, test):
    from ml.models.group_aware_sigmoid_calibration import GroupAwareSigmoidCalibrator
    sigmoid = GroupAwareSigmoidCalibrator().fit(cal, y)
    iso = IsotonicRegression(out_of_bounds="clip").fit(cal, y)

    def scale(p, temperature):
        p = np.clip(p, 1e-6, 1-1e-6)
        return 1/(1+np.exp(-np.log(p/(1-p))/temperature))

    temp = min((.5, 1., 2., 4.), key=lambda t: metrics.log_loss(y, scale(cal, t)))
    return {"platt": sigmoid.predict_proba(test)[:, 1], "isotonic": iso.predict(test),
            "temperature": scale(test, temp)}, dict(temperature=temp, platt=sigmoid.parameters(),
            iso_x=iso.X_thresholds_.tolist(), iso_y=iso.y_thresholds_.tolist())


def perturbed(path, mode):
    from copy import deepcopy
    from tools.vnext.telemetry import with_digest
    from tools.vnext.evidence import parse_time, to_iso
    events = read(path / "normalized-events.json")
    obs = read(path / "observation-bundle.json")
    if mode == "reverse":
        events.reverse()
    elif mode == "loss":
        events = events[::2]
    elif mode == "one":
        events = events[:1]
    elif mode == "repeat":
        repeat = deepcopy(events[0])
        repeat["temporal"]["ordering"]["sequence"] = len(events)
        events.append(with_digest(repeat, id_field="event_id", id_prefix="evt"))
    else:
        raise ValueError(mode)
    obs["event_refs"] = [dict(event_id=e["event_id"], canonical_digest=e["canonical_digest"]) for e in events]
    obs["aggregation"]["event_count"] = len(events)
    obs["telemetry_capability_refs"] = sorted({e["event_type"] for e in events})
    for key in ("event", "ingest"):
        obs["temporal_summary"][key+"_time"] = to_iso(max(parse_time(
            e["temporal"][key+"_timestamp"]) for e in events))
    obs = with_digest(obs, id_field="bundle_id", id_prefix="obs")
    graph = build_interaction_graph([obs], [events])
    # Изменённый поток уже не соответствует историческому входу Zeek.
    return project(build_feature_bundle(obs, events, interaction_graph=graph))


def stress(rows, names, x, model):
    groups = np.array([n.split(".")[0] for n in names])
    scenarios = {}
    for g in (NET, TEMP, HTTP, AUTH, CTX, GRAPH):
        altered = x.copy()
        altered[:, groups == g] = np.nan
        scenarios["no_"+g] = altered
    for factor in (.5, 2.):
        altered = x.copy()
        for i, n in enumerate(names):
            if n.endswith(("_rate", "_second")) and (n.startswith(TEMP) or n.endswith("_second")):
                altered[:, i] *= factor
            elif n.endswith("_ms"):
                altered[:, i] /= factor
        scenarios["rate_"+str(factor)] = altered
    sparse = x.copy()
    sparse[:, ::5] = np.nan
    scenarios["sparse"] = sparse
    paths = {sha(p / "manifest.json"): p for _, p in cases(ROOT)}
    for mode in ("loss", "repeat", "reverse", "one"):
        vectors = [perturbed(paths[r["source"]], mode) for r in rows]
        scenarios[mode] = np.array([[v[k] for k in names] for v in vectors], float)
    return {k: model.predict_proba(v)[:, 1].tolist() for k, v in scenarios.items()}


def summary(data):
    y = np.array([r["y"] for r in data["windows"]])
    unknown = np.array([r["scenario"] == UNKNOWN for r in data["windows"]])
    groups = np.array([r["group"] for r in data["windows"]])
    masks = {"all": np.ones(len(y), bool), "known": ~unknown, "unknown": unknown}
    masks.update({g: groups == g for g in sorted(set(groups))})
    report = {}
    if set(groups) != {k for k, v in SPLITS.items() if v == "test"}:
        raise ValueError("control groups")
    for name, result in data["predictions"].items():
        s = np.array(result["score"])
        d = np.array(result["decision"])
        if result["kind"] == "probability" and not np.array_equal(d, s >= .5):
            raise ValueError("probability decision mismatch")
        entry = {key: classify(y[m], s[m], d[m]) for key, m in masks.items()}
        if result["kind"] == "probability":
            if name not in ("logit", "tree", "forest", "knn", "boost", "short",
                            "platt", "isotonic", "temperature"):
                raise ValueError("unapproved probability")
            entry["calibration"] = calibration(y, s, unknown)
        entry["errors"] = [i for i in range(len(y)) if (d[i] == 1) != y[i]]
        report[name] = entry
    report["stress"] = {}
    for k, scores in data["stress"].items():
        scores = probability(scores)
        report["stress"][k] = classify(y, scores, (scores >= .5).astype(int))
    # Меняем предположение о разрешении сканирования только для анализа чувствительности.
    alt = y.copy()
    alt[[r["scenario"] == "scenario_approved_scanner" for r in data["windows"]]] = 1
    report["counterfactual"] = classify(alt, data["predictions"]["logit"]["score"],
                                        data["predictions"]["logit"]["decision"])
    base = report["logit"]["all"]
    report["prior_shift"] = {str(prior): dict(precision=prior*base["recall"] /
        max(1e-12, prior*base["recall"]+(1-prior)*base["fpr"]),
        error=prior*base["fnr"]+(1-prior)*base["fpr"]) for prior in (.01, .1, .5)}
    return report


def admit(status):
    if status != "insufficient_independent_groups":
        raise ValueError("promotion prohibited in B1")


def compare(expected, actual):
    """Межплатформенный допуск только для чисел с плавающей точкой."""
    if type(expected) is dict and type(actual) is dict:
        return expected.keys() == actual.keys() and all(compare(expected[k], actual[k]) for k in expected)
    if type(expected) is list and type(actual) is list:
        return len(expected) == len(actual) and all(compare(a, b) for a, b in zip(expected, actual))
    if isinstance(expected, float) and isinstance(actual, (float, np.floating)):
        return math.isclose(expected, actual, rel_tol=0, abs_tol=1e-9)
    return bool(expected == actual) if isinstance(actual, (np.integer, np.floating)) else type(expected) is type(actual) and expected == actual


def verify(data):
    expected = {"train": 20, "dev": 10, "calibration": 10, "test": 24}
    if (len(data["inputs"]) != sum(expected.values())
            or any(sum(r["split"] == k for r in data["inputs"]) != n for k, n in expected.items())
            or len(data["candidates"]) != 2):
        raise ValueError("incomplete protocol")
    for row in data["inputs"]:
        if SPLITS.get(row["group"]) != row["split"] or (row["scenario"] == UNKNOWN and row["split"] != "test"):
            raise ValueError("manifest split")
    if len(set(r["pcap"] for r in data["inputs"])) != len(data["inputs"]):
        raise ValueError("manifest overlap")
    if set(data["predictions"]) != set("heuristic prototype filin majority mad isolation logit tree forest knn boost short platt isotonic temperature union agreement".split()):
        raise ValueError("method inventory")
    if data["windows"] != [{k: r[k] for k in ("group", "scenario", "y", "bundle", "family")}
                           for r in data["inputs"] if r["split"] == "test"]:
        raise ValueError("control alignment")
    for candidate in data["candidates"]:
        if candidate["config"]["train"] != [r["source"] for r in data["inputs"] if r["split"] == "train"]:
            raise ValueError("candidate training manifest")
        if candidate["id"] != "proposal:b1:"+canonical_digest(candidate["config"])[:16]:
            raise ValueError("candidate mismatch")
        admit(candidate["status"])
    dev = [r["y"] for r in data["inputs"] if r["split"] == "dev"]
    for row in data["development"]["ablation"].values():
        if row is not None:
            scores = probability(row["scores"])
            if not compare(row, {"scores": scores.tolist(), **classify(dev, scores, scores >= .5)}):
                raise ValueError("ablation metrics")
    if not compare(data["metrics"], summary(data)):
        raise ValueError("inconsistent metrics")


def campaign(rows, out):
    check(rows)
    names, x = columns(rows)
    y = np.array([r["y"] for r in rows])
    tr, cal, test = [np.array([r["split"] == part for r in rows]) for part in ("train", "calibration", "test")]
    dev = development([r for r in rows if r["split"] in ("train", "dev")])
    trial = [r for r in rows if r["split"] == "test"]
    if len(trial) != 24 or tr.sum() != 20 or cal.sum() != 10:
        raise ValueError("unexpected campaign size")
    masks = {"short": np.isin(names, dev["short"])}
    results, costs, candidates = {}, {}, []

    target = np.concatenate((x[cal], x[test]))
    fitted = {}

    def record(key, scores, decision, kind="ranking"):
        results[key] = dict(score=np.asarray(scores).tolist(), decision=np.asarray(decision, int).tolist(),
                            kind=kind)

    def proba(key, p):
        record(key, p, probability(p) >= .5, "probability")

    for name in ("heuristic", "prototype", "filin"):
        record(name, [r["raw"][name][0] for r in trial], [r["raw"][name][1] for r in trial])
        costs[name] = describe_time([r["latency"][name] for r in trial])
    majority = int(y[tr].mean() > .5)
    record("majority", [majority]*len(trial), [majority]*len(trial))
    for name in ("mad", "isolation"):
        s, threshold, cost = anomaly(x[tr & (y == 0)], x[test], name)
        costs[name] = cost
        record(name, s, s > threshold)
        results[name]["threshold"] = threshold
    configs = {**make_methods(), "short": make_methods()["logit"]}
    for name, model in configs.items():
        mask = masks.get(name, np.ones(len(names), bool))
        scores, costs[name], fitted[name] = fit_model(model, x[tr][:, mask], y[tr],
                                                       target[:, mask], name, out)
        cut = int(cal.sum())
        proba(name, scores[cut:])
        if name in ("logit", "short"):
            config = dict(method=name, params=model.get_params(), names=np.array(names)[mask].tolist(),
                          train=[r["source"] for r in rows if r["split"] == "train"],
                          code=sha(Path(__file__)))
            candidates.append(dict(config=config, status="insufficient_independent_groups",
                                   id="proposal:b1:"+canonical_digest(config)[:16],
                                   coefficients=fitted[name][-1].coef_[0].tolist()))
        if name == "logit":
            calibrated, parameters = calibrate(scores[:cut], y[cal], scores[cut:])
            for k, p in calibrated.items():
                proba(k, p)
            parameters.update(input=scores[:cut].tolist(), y=y[cal].tolist())
    a, b = [np.array(results[n]["decision"]) for n in ("logit", "mad")]
    record("union", a | b, a | b, "binary")
    record("agreement", a & b, np.where(a == b, a, -1), "binary")
    z = fitted["logit"][:-1].transform(x)
    distance = np.linalg.norm(z[test, None, :]-z[tr][None, :, :], axis=2)/np.sqrt(z.shape[1])
    windows = [{k: r[k] for k in ("group", "scenario", "y", "bundle", "family")} for r in trial]
    data = dict(development=dev, windows=windows, predictions=results, calibration=parameters,
                candidates=candidates, costs=costs, stress=stress(trial, names, x[test], fitted["logit"]),
                nearest_rms=distance.min(1).tolist(), extraction=describe_time([r["extraction_ns"] for r in trial]),
                config={n: m.get_params() for n, m in configs.items()}, seed=SEED,
                inputs=[{k: r[k] for k in ("group", "split", "scenario", "y", "source", "pcap", "bundle", "family")}
                        for r in rows], fingerprint=canonical_digest([r["x"] for r in rows]),
                versions=[platform.python_version(), sklearn.__version__, np.__version__, joblib.__version__],
                platform=platform.platform(), cpu=platform.processor(), cores=psutil.cpu_count(),
                ram=psutil.virtual_memory().total, rss=psutil.Process().memory_info().rss,
                revision=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip())
    data["distribution"] = {}
    for j, name in enumerate(names):
        data["distribution"][name] = {}
        for role in sorted(set(SPLITS.values())):
            col = x[[r["split"] == role for r in rows], j]
            valid = col[np.isfinite(col)]
            data["distribution"][name][role] = [len(valid), *(
                np.percentile(valid, [25, 50, 75]).tolist() if len(valid) else [])]
    data["near_pairs"] = int((distance.min(1) < .1).sum())
    data["native_reasons"] = [r["raw"]["filin"][2] for r in trial]
    save(out / "primary.json", data)
    data = read(out / "primary.json")
    data["metrics"] = summary(data)
    verify(data)
    return data


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        OUT.mkdir(exist_ok=True, parents=True)
        if sys.argv[1:] == ["verify"]:
            verify(read(Path("docs/research/detection-b-results.json")))
        elif sys.argv[1:] == ["prepare"]:
            save(OUT / "windows.json", prepare())
        elif not sys.argv[1:]:
            current = prepare()
            save(OUT / "windows.json", current)
            result = campaign(current, OUT)
            save(OUT / "result.json", result)
            published = Path("docs/research/detection-b-results.json")
            if published.exists():
                reference = read(published)
                for key in ("inputs", "predictions", "stress", "metrics", "development", "fingerprint"):
                    if not compare(reference[key], result[key]):
                        raise ValueError("replay mismatch: " + key)
        else:
            raise SystemExit("use prepare, verify or no arguments")
