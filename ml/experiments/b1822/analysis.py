"""Сопоставление архивных окон, вклады модели, сдвиг и деградация."""

import json, itertools, math, psutil, time
from collections import Counter
import numpy as np
from scipy.stats import wasserstein_distance, ks_2samp
from scipy.spatial.distance import cdist
from scipy.special import expit
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import balanced_accuracy_score
from ml.experiments.b1317.study import frozen, base, predict
from ml.experiments.b1317.audit import metrics
from ml.experiments.behavior_b47 import BLOCKS
from .archive import (
    ROOT,
    OUT,
    DOC,
    DEST,
    REASONS,
    SEED,
    verified,
    check,
    sha,
    read,
    save,
    rows,
)
from .archive import SPEC
from .risk import assess, paired

FIELDS = base.NAMES
SETS = {**BLOCKS, "dns_auth": ("dns_negative", "auth_failure")}


def summary(x):
    return (
        [float(v) for v in np.quantile(x, [0, 0.25, 0.5, 0.75, 1])] if len(x) else None
    )


def shifts(train, data):
    a, b = base.matrix(train), base.matrix(data)
    outside = (b < np.nanmin(a, 0)) | (b > np.nanmax(a, 0))
    out = {}
    for i, k in enumerate(FIELDS):
        x, y = a[:, i], b[:, i]
        x, y = x[np.isfinite(x)], y[np.isfinite(y)]
        stat = dict(
            n=len(y),
            missing=len(b) - len(y),
            outside=int(outside[:, i].sum()),
            train=summary(x),
            source=summary(y),
            constant=len(set(y)) == 1,
        )
        if len(y):
            scale = math.sqrt((x.var() + y.var()) / 2)
            stat.update(
                ks=float(ks_2samp(x, y, method="asymp").statistic),
                wasserstein=wasserstein_distance(x, y),
                smd=float((y.mean() - x.mean()) / scale) if scale else None,
            )
        out[k] = stat
    return dict(
        fields=out,
        outside=int(outside.any(1).sum()),
        available=summary(np.isfinite(b).sum(1)),
        n=len(data),
    )


def breakdown(model, data, train):
    X = base.matrix(data)
    tx = model[0].transform(X)
    ref = model[0].transform(base.matrix(train))
    coef = model[-1].coef_[0]
    intercept = float(model[-1].intercept_[0])
    contrib = tx * coef
    logit = intercept + contrib.sum(1)
    probs = model.predict_proba(X)[:, 1]
    if not np.allclose(expit(logit), probs, rtol=0, atol=1e-12):
        raise ValueError("decomposition")

    def explain(i):
        x = data[i]
        return dict(
            **{
                k: x[k]
                for k in (
                    "id",
                    "slot",
                    "client",
                    "env",
                    "group",
                    "family",
                    "duration",
                    "links",
                    "gaps",
                    "v",
                )
            },
            time=x["trace"]["time"],
            refs=x["trace"]["refs"],
            transformed=tx[i].tolist(),
            terms=contrib[i].tolist(),
            logit=float(logit[i]),
            p=float(probs[i]),
            distances={
                k: float(cdist(tx[i : i + 1], ref, k).min())
                for k in ["cityblock", "euclidean"]
            }
        )

    pairs = []
    for i in np.flatnonzero(probs >= 0.5):
        x = data[i]

        def cost(j):
            z = data[j]
            return (
                x["env"] != z["env"],
                x["client"] != z["client"],
                abs(len(x["links"]) - len(z["links"])),
                abs(x["duration"] - z["duration"]),
                abs(x["v"]["rate"] - z["v"]["rate"]),
            )

        j = min(
            (
                j
                for j, z in enumerate(data)
                if z["group"] != x["group"]
                and z["family"] == x["family"]
                and probs[j] < 0.5
            ),
            key=cost,
        )
        pairs.append(
            dict(
                case=explain(i),
                control=explain(j),
                flips=[k for k, t in zip(FIELDS, contrib[i]) if logit[i] - t < 0],
            )
        )
    strata = {}
    for key in ["family", "env", "client", "requests", "duration", "rate", "joint"]:

        def label(x):
            if key == "joint":
                return (x["family"], x["env"], len(x["links"]))
            if key == "requests":
                return len(x["links"])
            if key == "duration":
                return int(x["duration"] * 10)
            if key == "rate":
                return int(x["v"]["rate"] / 10)
            return x[key]

        values = [label(x) for x in data]
        strata[key] = {
            str(v): [
                int(sum(probs[j] >= 0.5 for j, z in enumerate(values) if z == v)),
                values.count(v),
            ]
            for v in set(values)
        }
    return dict(
        pairs=pairs,
        features=list(FIELDS),
        coef=coef.tolist(),
        intercept=intercept,
        median=model[0][0].statistics_.tolist(),
        mean=model[0][1].mean_.tolist(),
        scale=model[0][1].scale_.tolist(),
        strata=strata,
    )


def abstain(data):
    def count(key):
        return dict(Counter(key(x) for x in data))

    def table(fn):
        out = {}
        for x in data:
            t = out.setdefault(str(fn(x)), Counter())
            t.update(["n"] + x["trace"]["reasons"])
        return {k: dict(v) for k, v in out.items()}

    policy = {}
    for n in range(5):
        for omit in itertools.combinations(REASONS, n):
            policy["+".join(omit) or "original"] = sum(
                not set(x["trace"]["reasons"]).difference(omit)
                and x["trace"]["stages"]["suspiciousness"] != "insufficient_evidence"
                for x in data
            )
    traces = [x["trace"] for x in data]
    return dict(
        combinations=count(lambda x: "+".join(x["trace"]["reasons"])),
        groups=count(
            lambda x: str(
                sorted(k for k, v in x["trace"]["groups"].items() if v == "AVAILABLE")
            )
        ),
        components=[sum(bool(t["component"][i]) for t in traces) for i in range(2)],
        stages=count(lambda x: x["trace"]["stages"]["suspiciousness"]),
        quality=count(lambda x: str(x["q"]["flag"])),
        matrix={
            k: {
                j: sum(k in t["reasons"] and j in t["reasons"] for t in traces)
                for j in REASONS
            }
            for k in REASONS
        },
        policy=policy,
        tied=sum(len(t["winners"][1]) > 1 for t in traces),
        tieConflict=sum(
            bool(t["common"]) and REASONS[3] in t["reasons"] for t in traces
        ),
        tieAccepted=sum(
            bool(t["common"])
            and not set(t["reasons"]) - {REASONS[3]}
            and t["stages"]["suspiciousness"] != "insufficient_evidence"
            for t in traces
        ),
        by={k: table(lambda x: x[k]) for k in ["client", "env", "family"]},
        duration100ms=table(lambda x: int(x["duration"] * 10)),
        margin=summary([t["signals"]["hypothesis_margin"] for t in traces]),
        distance=summary([t["signals"]["nearest_distance"] for t in traces]),
    )


def split_check(g, tr, te):
    if set(g[tr]) & set(g[te]):
        raise ValueError("group leak")


def origin(sim, lab):
    samples = [x for x in sim if not x["y"]] + lab
    y = np.array([x["group"].startswith("run") for x in samples])
    g = np.array([x["group"] for x in samples])
    out = {}
    shared = [k for k in FIELDS if all(x["v"][k] != None for x in samples)]
    for name, keys in dict(
        shared=shared,
        **{k: [v for v in vals if v in shared] for k, vals in SETS.items()}
    ).items():
        if not keys:
            continue
        X = base.matrix(samples, keys)
        scores = []
        for tr, te in StratifiedGroupKFold(5, shuffle=True, random_state=SEED).split(
            X, y, g
        ):
            split_check(g, tr, te)
            model = base.b.make_pipeline(
                base.b.transformer(),
                LogisticRegression(class_weight="balanced", random_state=SEED),
            ).fit(X[tr], y[tr])
            scores.append(balanced_accuracy_score(y[te], model.predict(X[te])))
        out[name] = dict(fields=keys, folds=scores, mean=float(np.mean(scores)))
    return out


def losses(data, pred, models):
    out = {}
    for mode in list(data[0]["loss"]) + list(SETS):
        sub = []
        ids = []
        for i, x in enumerate(data):
            if mode in SETS:
                v = {k: None if k in SETS[mode] else a for k, a in x["v"].items()}
            else:
                v = x["loss"][mode]["v"]
            if v is not None:
                sub.append(dict(v=v, q=x["q"]))
                ids.append(i)
        alt, _ = predict(models, sub)
        y = np.array([data[i]["y"] for i in ids])
        g = np.array([data[i]["group"] for i in ids])
        out[mode] = {}
        for k in ("D2", "D3", "D4", "D5"):
            d = alt[k][1]
            p = pred[k][1][ids]
            diff = d - p
            neg = y == 0
            out[mode][k] = dict(
                n=len(y),
                groups=len(set(g)),
                negative=int(neg.sum()),
                fp=int(d[neg].sum()),
                tp=int(d[~neg].sum()),
                recall=float(d[~neg].mean()) if y.any() else None,
                fpr=float(d[neg].mean()),
                changed=int(sum(d != p)),
                delta=float(diff[neg].mean()),
                ci=paired(diff[neg], g[neg]),
            )
    return out


def load(name):
    with verified(name).open(encoding="utf8") as f:
        return [json.loads(s) for s in f]


def conditions(data, pred):
    result = {}
    for name in (
        "env",
        "family",
        "client",
        "requests",
        "duration",
        "rate",
        "connections",
    ):
        strata = {}
        for i, x in enumerate(data):
            if name in ("env", "family", "client"):
                key = x[name]
            elif name == "requests":
                key = len(x["links"])
            elif name == "connections":
                key = len(set(link[3] for link in x["links"]))
            elif name == "duration":
                key = int(x["duration"] * 10)
            else:
                key = int(x["v"]["rate"] / 10)
            strata.setdefault(str(key), []).append(i)
        result[name] = {}
        for key, ix in strata.items():
            result[name][key] = dict(
                n=len(ix),
                runs=len(set(data[i]["group"] for i in ix)),
                methods={
                    k: dict(fp=int(sum(d[ix])), mean=float(p[ix].mean()))
                    for k, (p, d) in pred.items()
                },
            )
    return result


def main():
    t = time.monotonic()
    result = read(OUT / "results.json")
    check(ROOT / "predictions.json", result["predictions"])
    prev = {x["id"]: x for x in read(ROOT / "predictions.json")}
    train = [x for x in rows() if x["phase"] == "training"]
    models = frozen()
    lab, sim = load("lab"), load("sim")
    out = dict(
        B18=abstain(lab),
        B19=breakdown(models["D2"], lab, train),
        origin=origin(sim, lab),
        archive={m: read(DEST / (m + ".manifest"))["digest"] for m in ["lab", "sim"]},
    )
    for name, data in [("lab", lab), ("sim", sim)]:
        pred, z = predict(models, data)
        y = np.array([x["y"] for x in data])
        for k, (p, d) in pred.items():
            if not np.allclose(
                np.column_stack([p, d]),
                [prev[x["id"]]["pred"][k] for x in data],
                atol=1e-12,
                rtol=0,
            ):
                raise ValueError(k)
        if name == "lab":
            out["conditions"] = conditions(data, pred)
        out[name] = dict(
            shift=shifts(train, data),
            metrics={
                k: metrics(y, p, d, k in ("D2", "D3", "D4"))
                for k, (p, d) in pred.items()
            },
            loss=losses(data, pred, models),
            risk=assess(data, pred, z, models),
        )
    hist = read(OUT.parent / "detection-b47-results.json")["holdout_rows"]
    if any(
        set(x["quality"]["sources"]) != {"http.request", "network.flow"} for x in hist
    ):
        raise ValueError("historical sources")
    prior = [
        dict(
            v=dict(x["values"], dns_negative=None, auth_failure=None),
            q=x["quality"],
            group=x["group"],
            family=x["family"],
            y=0,
        )
        for x in hist
    ]
    pr, z = predict(models, prior)
    out["B7"] = dict(
        shift=shifts(train, prior),
        metrics={
            k: metrics(np.zeros(len(hist)), p, d, k in ("D2", "D3", "D4"))
            for k, (p, d) in pr.items()
        },
        risk=assess(prior, pr, z, models),
    )
    out["coverage"] = SPEC["coverage"]
    out["B18"]["bySlot"] = {str(j): sum(x["slot"] == j for x in lab) for j in range(20)}
    save(DOC / "results.json", out)
    print(time.monotonic() - t, psutil.Process().memory_info().peak_wset)


if __name__ == "__main__":
    main()
