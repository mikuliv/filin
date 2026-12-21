"""Парные оценки с блоками равных рангов. Положительное событие — ошибка."""

import numpy as np
from sklearn.metrics import roc_auc_score, average_precision_score
from scipy.stats import rankdata
from .archive import SPEC, SEED

C = np.asarray(SPEC["coverage"])


def draw(g):
    labels, ids = np.unique(g, return_inverse=True)
    if len(labels) < 2:
        raise ValueError("one cluster")
    rng = np.random.default_rng(SEED)
    return (
        rng.multinomial(len(labels), np.full(len(labels), 1 / len(labels)), size=2000),
        ids,
    )


def ci(v):
    v = np.asarray(v, float)
    v = v[np.isfinite(v)]
    return np.quantile(v, [0.025, 0.975]).tolist() if len(v) >= 1900 else None


def paired(diff, g):
    w, ids = draw(g)
    return ci((w @ np.bincount(ids, weights=diff)) / (w @ np.bincount(ids)))


def curve(e, s):
    e = np.asarray(e, int)
    if not np.isfinite(s).all() or len(e) != len(s) or not len(e):
        raise ValueError("scores")
    _, idx, n = np.unique(s, return_inverse=True, return_counts=True)
    cum = np.bincount(idx, weights=e).cumsum()
    stops = n.cumsum()
    counts = np.interp(C * len(e), np.r_[0, stops], np.r_[0, cum])
    area = float(np.average(cum / stops, weights=n))
    ideal = np.maximum(0, np.arange(1, len(e) + 1) - (len(e) - e.sum())) / np.arange(
        1, len(e) + 1
    )
    return dict(
        risk=(counts / (C * len(e))).tolist(),
        acceptedErrors=counts.tolist(),
        aurc=area,
        excess=area - float(ideal.mean()),
        ap=average_precision_score(e, s) if len(set(e)) > 1 else None,
        roc=roc_auc_score(e, s) if len(set(e)) > 1 else None,
    )


def weighted80(e, s, w, ids):
    _, idx = np.unique(s, return_inverse=True)
    order = np.argsort(idx)
    end = np.r_[np.flatnonzero(np.diff(idx[order])) + 1, len(e)] - 1
    out = []
    for batch in np.array_split(w, 40):
        weight = batch[:, ids[order]]
        n = weight.cumsum(1)[:, end]
        errors = (weight * e[order]).cumsum(1)[:, end]
        target = 0.8 * n[:, -1]
        j = (n >= target[:, None]).argmax(1)
        i = np.arange(len(j))
        prev = np.where(j, n[i, j - 1], 0)
        a = np.where(j, errors[i, j - 1], 0)
        out.extend(
            (a + (target - prev) * (errors[i, j] - a) / (n[i, j] - prev)) / target
        )
    return np.array(out)


def gap(x, y, prob):
    if not prob:
        raise ValueError("scale")
    return abs(x - y)


def assess(data, pred, z, models):
    y = np.array([x["y"] for x in data])
    g = np.array([x["group"] for x in data])
    family = np.array([x["family"] for x in data])
    q = np.array([x["q"]["flag"] for x in data], float)
    missing = np.array([sum(v is None for v in x["v"].values()) / 15 for x in data])
    w, ids = draw(g)
    result = {}
    for k in ("D2", "D3", "D4", "D5"):
        p, d = pred[k]
        peer = "D3" if k == "D2" else "D2"
        other, b = pred[peer]
        if min(d) < 0 or min(b) < 0:
            raise ValueError("abstention")
        e = d != y
        conflict = d != b
        threshold = models["D5"][2] if k == "D5" else 0.5
        u = -abs(p - threshold)
        scores = dict(
            distance=u,
            conflict=conflict.astype(float),
            combined=u + 0.1 * conflict,
            missing=missing,
            flag=q,
            quality=u + 0.1 * np.maximum(q, missing),
            rankGap=abs(rankdata(p) - rankdata(other)) / len(p),
        )
        if k != "D5":
            a = np.clip(p, 1e-14, 1 - 1e-14)
            scores.update(
                confidence=-np.maximum(p, 1 - p),
                entropy=-a * np.log(a) - (1 - a) * np.log(1 - a),
                gap=gap(p, other, True),
            )
        if k == "D3":
            scores["meta"] = models["meta"].predict_proba(z)[:, 1]
        curves = {name: curve(e, v) for name, v in scores.items()}
        alt = scores["combined"]
        gain = weighted80(e, u, w, ids) - weighted80(e, alt, w, ids)

        def leave(mask):
            return (
                curve(e[mask], u[mask])["risk"][3]
                - curve(e[mask], alt[mask])["risk"][3]
            )

        def total(a):
            return w @ np.bincount(ids, weights=a)

        with np.errstate(divide="ignore", invalid="ignore"):
            delta = total(e & conflict) / total(conflict) - total(
                e & ~conflict
            ) / total(~conflict)
        result[k] = dict(
            peer=peer,
            errors=int(e.sum()),
            bothWrong=int(sum(e & ~conflict)),
            caught=int(sum(e & conflict)),
            false=int(sum(~e & conflict)),
            n=len(y),
            groups=len(set(g)),
            deltaCI=ci(delta),
            scores=curves,
            gainCI=ci(gain),
            gain=leave(np.ones(len(y), bool)),
            omitFamily={str(v): leave(family != v) for v in set(family)},
        )
    return result
