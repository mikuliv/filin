"""B16 и B17. Только зафиксированные экземпляры. Групповой анализ."""

from collections import Counter
import json, time, sys, re, hashlib, io
import joblib, numpy as np, psutil
from sklearn import metrics as sk
from scipy.stats import rankdata
from threadpoolctl import threadpool_limits
from ml.experiments import reliability_b812 as base
from .audit import ROOT, DOC, OLD, OUT, save, read, sha, metrics, ratio, curve, rows
from .observations import CACHE, DATA, verify


def frozen():
    lock = read(DOC / "b812-lock.json")
    binary = (OLD / "models.joblib").read_bytes()
    if (
        hashlib.sha256(binary).hexdigest() != lock["checks"]["models.joblib"]
        or lock["features"] != list(base.NAMES)
        or lock["compact"] != list(base.COMPACT)
    ):
        raise ValueError("lock")
    return joblib.load(io.BytesIO(binary))


def predict(models, data):
    p, z = base.signals(models, data)
    scale, center, t = models["D5"]
    s = np.mean(abs(scale.transform(base.matrix(data)) - center), axis=1)
    scores = {"D0": np.zeros(len(p)), "D3": p, "D5": s}
    for k in ("D2", "D4"):
        scores[k] = models[k].predict_proba(
            base.matrix(data, base.COMPACT if k == "D4" else base.NAMES)
        )[:, 1]
    result = {k: (v, (v >= 0.5).astype(int)) for k, v in scores.items()}
    result["D5"] = s, (s > t).astype(int)
    if "native" in data[0]:
        result["D1"] = tuple(np.array([x["native"][i] for x in data]) for i in [0, 1])
    return result, z


def sample(groups):
    ix = np.array([np.flatnonzero(groups == g) for g in np.unique(groups)])
    if len(ix) < 2:
        raise ValueError("groups")
    rng = np.random.default_rng(1317)
    for _ in range(2000):
        yield ix[rng.integers(len(ix), size=len(ix))].ravel()


def interval(values):
    v = [x for x in values if x is not None and np.isfinite(x)]
    return dict(
        valid=len(v),
        limits=np.quantile(v, [0.025, 0.975]).tolist() if len(v) >= 1900 else None,
    )


def delta(e, d):
    return float(e[d].mean() - e[~d].mean()) if d.any() and (~d).any() else None


def adjusted(e, d, x):
    pairs = []
    for v in set(x):
        ix = x == v
        effect = delta(e[ix], d[ix])
        if effect is not None:
            pairs.append((int(ix.sum()), effect))
    return dict(
        overlap=sum(n for n, v in pairs),
        delta=ratio(sum(n * v for n, v in pairs), sum(n for n, v in pairs)),
    )


def diagnostics(y, pred, z, groups, data):
    p, b = pred["D3"]
    q, a = pred["D2"]
    e = b != y
    d = a != b
    u = z[:, 0]
    quality = z[:, 2]
    scores = dict(
        confidence=u,
        conflict=d.astype(float),
        combined=u + 0.1 * d,
        quality=u + 0.1 * quality,
    )

    def result(s):
        return dict(
            **curve(e, s),
            roc=sk.roc_auc_score(e, s) if len(set(e)) > 1 else None,
            ap=sk.average_precision_score(e, s) if len(set(e)) > 1 else None,
        )

    def bins(x):
        return np.searchsorted(np.quantile(x, [0.25, 0.5, 0.75]), x)

    controls = dict(
        confidence=bins(u),
        novelty=bins(z[:, 1]),
        quality=quality,
        volume=bins([x["q"]["n"] for x in data]),
        env=np.array([x["env"] for x in data]),
        family=np.array([x["family"] for x in data]),
        truth=y,
    )
    diff = []
    gain = []
    for ix in sample(groups):
        diff.append(delta(e[ix], d[ix]))
        gain.append(
            curve(e[ix], u[ix])["risk80"]
            - curve(e[ix], scores["combined"][ix])["risk80"]
        )
    return dict(
        errors=int(sum(e)),
        conflicts=int(sum(d)),
        caught=int(sum(d & e)),
        missed=int(sum(~d & e)),
        false=int(sum(d & ~e)),
        riskConflict=ratio(sum(d & e), sum(d)),
        riskAgree=ratio(sum(~d & e), sum(~d)),
        delta=delta(e, d),
        ci=interval(diff),
        gain=interval(gain),
        gap=float(np.mean(abs(p - q))),
        rankGap=float(np.mean(abs(rankdata(p) - rankdata(q))) / len(p)),
        scores={k: result(s) for k, s in scores.items()},
        controls={k: adjusted(e, d, x) for k, x in controls.items()},
        context="NOT_ESTIMABLE",
    )


def summarize(y, pred, groups):
    out = {}
    for k, (p, d) in pred.items():
        m = metrics(y, p, d, k in ("D2", "D3", "D4", "C5-R"))
        m["alarmRate"] = ratio(m["fp"], sum(y == 0))
        m["groups"] = len(set(groups))
        out[k] = m
    return out


def study(data, y, models, synthetic=False):
    groups = np.array([x["index" if synthetic else "group"] for x in data])
    pred, z = predict(models, data)
    if synthetic:
        h = read(DOC / "b812-results.json")["holdout"]
        for k, (p, d) in pred.items():
            assert np.allclose(
                p, h["predictions"][k][0], rtol=0, atol=1e-12
            ) and np.array_equal(d, h["predictions"][k][1]), k
        masked = [
            dict(
                v={
                    k: (
                        None
                        if k in ("dns_negative", "auth_failure", "account_share")
                        else v
                    )
                    for k, v in x["v"].items()
                },
                q=x["q"],
            )
            for x in data
        ]
    else:
        masked = [dict(v=x["masked"], q=x["q"]) for x in data]
    if synthetic:
        from ml.experiments.campaign_b812 import events
        from .observations import lab, vector

        no_http = []
        for i, x in enumerate(data):
            path = OLD / x["id"] / "data" / f"{i%20}.json"
            raw = lab._raw_ref(path, x["id"] + "/" + path.name, "jsonl")
            ev = events(x, read(path), raw)
            v, q = vector(
                [r for r in ev if r["event_type"] != "http.request"], x["end"]
            )
            no_http.append(dict(v=v, q=q))
        http, _ = predict(models, no_http)
    alt, _ = predict(models, masked)
    if not synthetic:
        from .legacy import load, legacy, old

        hist = legacy()
        previous = [x for group in sorted(set(groups)) for x in load(int(group[3:]))]
        if [x["id"] for x in previous] != [x["obs"]["bundle_id"] for x in data] or hist[
            "C5"
        ][1] != sorted(previous[0]["x"]):
            raise ValueError("alignment C5")
        pred["C5-R"] = old.predict(hist, previous, "C5")
    out = dict(
        metrics=summarize(y, pred, groups),
        masked=summarize(y, alt, groups),
        G8=diagnostics(y, pred, z, groups, data),
        intervals={},
    )
    if synthetic:
        out["without_http"] = summarize(y, http, groups)
    for key in ["env", "client"] if not synthetic else ["gen"]:
        values = np.array([x[key] for x in data])
        out[key] = {}
        for v in sorted(set(values)):
            take = values == v
            out[key][str(v)] = summarize(
                y[take],
                {k: (p[take], d[take]) for k, (p, d) in pred.items()},
                groups[take],
            )
    fp = {k: (d == 1) & (y == 0) for k, (p, d) in pred.items()}
    contrasts = {
        **fp,
        "D3-D2": fp["D3"].astype(int) - fp["D2"],
        "masked-D2": (alt["D2"][1] == 1).astype(int) * (y == 0) - fp["D2"],
    }
    for k, v in contrasts.items():
        out["intervals"][k] = interval(
            [v[ix].sum() / np.count_nonzero(y[ix] == 0) for ix in sample(groups)]
        )
    out["perGroup"] = {
        str(g): [int(sum(v[groups == g])) for v in (fp["D2"], fp["D3"])]
        for g in sorted(set(groups))
    }
    return out, [
        dict(
            id=x["digest"] if synthetic else x["obs"]["bundle_id"],
            group=str(g),
            y=int(y[i]),
            signals=z[i].tolist(),
            pred={k: [float(p[i]), int(d[i])] for k, (p, d) in pred.items()},
            masked={k: [float(p[i]), int(d[i])] for k, (p, d) in alt.items()},
        )
        for i, (g, x) in enumerate(zip(groups, data))
    ]


def collect():
    data = []
    receipts = []
    excluded = []
    seen = set()
    for i in range(152):
        folder = DATA / f"run{i:03}"
        m = verify(folder)
        receipts.append(m)
        key = m["files"]["traffic.pcap"]
        if key in seen:
            raise ValueError("duplicate capture")
        seen.add(key)
        if i < 2:
            continue
        if not re.search(
            r"^0 packets dropped by kernel",
            (folder / "raw/sensor.txt").read_text(),
            re.M,
        ):
            excluded.append(i)
            continue
        part = read(CACHE / (folder.name + ".json"))
        if len(part) != 20 or any(
            x["group"] != folder.name or x["slot"] != j for j, x in enumerate(part)
        ):
            raise ValueError("group")
        for x in part:
            if x["obs"]["raw_evidence_refs"][-1]["sha256"] != key:
                raise ValueError("capture")
            data.append(
                {
                    k: x[k]
                    for k in (
                        "obs",
                        "v",
                        "masked",
                        "q",
                        "native",
                        "env",
                        "family",
                        "group",
                        "client",
                        "state",
                    )
                }
            )
    return data, receipts, excluded


def main():
    t = time.monotonic()
    data, m, excluded = collect()
    models = frozen()
    synth = [x for x in rows() if x["phase"] == "holdout"]
    hist, hp = study(synth, np.array([x["y"] for x in synth]), models, True)
    lab, lp = study(data, np.zeros(len(data), int), models)
    ext = read(ROOT / "registry/ctu48.json")
    from .ingest import process

    if process(ext["source"]) != ext:
        raise ValueError("registry mismatch")
    del ext["records"]
    result = dict(
        legacy={p.name: sha(p) for p in (ROOT / "legacy").glob("run???.json")},
        external=ext,
        lab=lab,
        B12=hist,
        profiles=len(set(x["family"] for x in data)),
        facts=dict(Counter(x["state"] for x in data)),
        excluded=excluded,
        seconds=sum(x["seconds"] for x in m),
        observed=sum(x["observation"] or 0 for x in m),
        rss=max(x["rss"] or 0 for x in m),
        bytes=sum(x["bytes"] for x in m),
        pilot=m[:2],
        attempts=len(list(DATA.glob("run*/raw/traffic.pcap"))),
        cache={p.name: sha(p) for p in CACHE.glob("run???.json")},
        receipts={p.parent.name: sha(p) for p in DATA.glob("run???/receipt.json")},
    )
    if len(set(x["id"] for x in hp + lp)) != len(hp + lp):
        raise ValueError("overlap")
    path = ROOT / "predictions.json"
    for p, v in [(path, hp + lp), (OUT / "results.json", result)]:
        if p.exists():
            if read(p) != v:
                raise ValueError("changed " + str(p))
        else:
            save(p, v)
        result["predictions"] = sha(path)
    print("analysis", time.monotonic() - t, psutil.Process().memory_info().rss)


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        main()
