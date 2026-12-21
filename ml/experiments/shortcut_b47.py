"""Парные контрасты. Перестановка знаков на уровне запуска стенда."""
import itertools
from collections import defaultdict

import numpy as np
from sklearn.metrics import balanced_accuracy_score
from sklearn.model_selection import GroupKFold, cross_val_predict
from threadpoolctl import threadpool_limits

from ml.experiments import audit_b47 as a
from ml.experiments.campaign_b47 import ROOT, b
from ml.experiments.normal_http_b import load_models


def interval(values):
    v = np.asarray(values, float)
    if not len(v) or not np.isfinite(v).all():
        raise ValueError("invalid effect")
    rng = np.random.default_rng(4711)
    means = rng.choice(v, size=(2000, len(v))).mean(axis=1)
    return dict(n=len(v), mean=float(v.mean()), ci=np.quantile(means, [.025, .975]).tolist())


def sign_test(diffs):
    if not 0 < len(diffs) <= 16:
        raise ValueError("unsupported design")
    signs = np.array(list(itertools.product([-1, 1], repeat=len(diffs))))
    p = float(np.mean(abs(signs @ diffs) >= abs(sum(diffs))-1e-10))
    return dict(**interval(diffs), p=p, adjusted=min(1., 2*p), effects=diffs)


def contrasts(rows, scores):
    clusters = defaultdict(dict)
    for r, score in zip(rows, scores, strict=True):
        profile, n, d, reuse = r["cell"]
        if n in (4, 12):
            key = n, d, reuse
            if key in clusters[r["group"]]:
                raise ValueError("duplicate cell")
            clusters[r["group"]][key] = int(score >= .5)
    result = {}
    for axis, title in enumerate(("length", "pause", "reuse")):
        effects, flips = [], 0
        for table in clusters.values():
            if len(table) != 8:
                raise ValueError("incomplete factorial")
            diffs = []
            for key, value in table.items():
                lo, hi = ((4, 12), (10, 90), (False, True))[axis]
                if key[axis] == hi:
                    other = list(key)
                    other[axis] = lo
                    diffs.append(value-table[tuple(other)])
            effects.append(float(np.mean(diffs)))
            flips += sum(map(abs, diffs))
        result[title] = dict(**sign_test(effects), flips=flips)
    result["length_reuse"] = interval([
        float(np.mean([(t[12,d,True]-t[4,d,True])-(t[12,d,False]-t[4,d,False]) for d in (10,90)]))
        for t in clusters.values()])
    return result


def vanilla(rows):
    scores = {}
    for name, (model, fields) in load_models().items():
        x = np.array([[r["x"][k] for k in fields] for r in rows], float)
        scores[name] = model.predict_proba(x)[:, 1]
    return scores


def associations(rows, p):
    def factor(r):
        http = [e["payload"] for e in r["events"] if e["event_type"] == "http.request"]
        return dict(clients=1+r["config"]%2, background=int(r["config"] >= 2),
                    errors=int(any(h["status_code"] >= 400 for h in http)),
                    resources=len({h["path"] for h in http}), flows=r["types"]["network.flow"],
                    duration_ms=round(1000*r["duration"], 2), rate=len(http)/max(r["duration"], 1e-6))
    values = [factor(r) for r in rows]
    result = {}
    for key in values[0]:
        x = np.array([v[key] for v in values])
        cut = float(np.median(x)) if len(set(x)) > 2 else float(x.min())
        result[key] = dict(cut=cut, groups=[dict(n=int(mask.sum()), alarms=int(sum(p[mask] >= .5)),
                                                 runs=len({r["group"] for r,m in zip(rows,mask) if m}))
                                            for mask in (x <= cut, x > cut)])
    return result


def probe(rows, key, fields=None):
    y = [str(r[key]) for r in rows]
    groups = [r["group"] for r in rows]
    names, x = b.columns(rows)
    if fields:
        x = x[:, [n.split(".")[0] in fields for n in names]]
    model = b.make_pipeline(b.transformer(), b.make_methods()["forest"])
    pred = cross_val_predict(model, x, y, groups=groups, cv=GroupKFold(len(set(groups))))
    return dict(balanced=float(balanced_accuracy_score(y, pred)), labels=sorted(set(y)),
                groups=len(set(groups)), n=len(y))


def study(rows):
    train = [r for r in rows if r["split"] == "training"]
    pred = vanilla(train)
    out = {k:dict(pairs=contrasts(train,p), associations=associations(train,p),
                  alarms=int(sum(p >= .5)), scores=p.tolist()) for k,p in pred.items()}
    old = [r for r in rows if r["source"] == "B1" and r["split"] in ("train", "dev")]
    out["environment"] = probe(train, "config")
    out["environment_http"] = probe(train, "config", [b.HTTP])
    out["generator"] = probe(old, "generator")
    out["auth_source"] = probe([dict(r, auth=int("auth.attempt" in r["types"])) for r in old],
                               "auth", [b.NET, b.TEMP])
    return out


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        output = study(b.read(ROOT/"development.json"))
        b.save(ROOT/"shortcut.json", output)
        for key in ("logit", "forest", "short"):
            print(key, output[key]["alarms"], {k:v["mean"] for k,v in output[key]["pairs"].items()})
        print(output["environment"])
