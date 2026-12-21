"""Область сравнения строится исключительно по обучению и калибровке."""

import numpy as np
from scipy.spatial.distance import cdist
from ml.experiments.b1317.study import base
from ml.experiments.b1822.risk import weighted80, curve, ci
from .inputs import REPORT, read


def draw(g):
    labels, ids = np.unique(g, return_inverse=True)
    n = len(labels)
    if n < 2:
        raise ValueError("one cluster")
    rng = np.random.default_rng(read(REPORT / "protocol.json")["seed"])
    return rng.multinomial(n, np.full(n, 1 / n), size=2000), ids


def paired(diff, g):
    w, ids = draw(g)
    return ci((w @ np.bincount(ids, weights=diff)) / (w @ np.bincount(ids)))


def matrix(rows):
    if not rows or any(set(x["v"]) != set(base.NAMES) for x in rows):
        raise ValueError("schema")
    return base.matrix(rows)


def nearest(a, b):
    if (
        a.ndim != 2
        or b.ndim != 2
        or not a.shape[1]
        or a.shape[1] != b.shape[1]
        or not np.isfinite(a).all()
        or not np.isfinite(b).all()
    ):
        raise ValueError("coordinates")
    return cdist(a, b).min(axis=1)


def reference(train, cal, models):
    ids = []
    for data, phase in ((train, "training"), (cal, "calibration")):
        g = {x["index"] for x in data}
        if len(g) < 2 or any(x["phase"] != phase for x in data):
            raise ValueError("partition")
        ids.append(g)
    if ids[0] & ids[1] or {x["digest"] for x in train} & {x["digest"] for x in cal}:
        raise ValueError("overlap")
    X = matrix(train)
    if not np.isfinite(X).all():
        raise ValueError("training missing")
    prep = models["D2"][0]
    z = prep.transform(X)
    if not np.array_equal(z, models["D3"][0].transform(X)):
        raise ValueError("different scaling")
    lo, q1, q9, hi = np.quantile(X, [0, 0.01, 0.99, 1], axis=0)
    cut = np.quantile(
        nearest(prep.transform(matrix(cal)), z), [0.95, 0.99], method="higher"
    )
    active = np.flatnonzero(lo != hi)
    if len(active) < 2:
        raise ValueError("insufficient variation")
    corr = np.corrcoef(X[:, active].T)
    keep = []
    for j, k in enumerate(active):
        if all(abs(corr[j, i]) < 0.9 for i in keep):
            keep.append(j)
    selected = active[keep]
    rate = [base.NAMES.index(k) for k in ("rate", "gap_median", "gap_mad_ratio")]

    def evaluate(data):
        x = matrix(data)
        norm = prep.transform(x)
        dist = nearest(norm, z)
        states = np.select(
            [np.isfinite(x).sum(1) < 2, dist > cut[1], dist > cut[0]],
            ["insufficient", "outside", "border"],
            default="inside",
        )
        raw = prep[0].transform(x)
        bounds = lambda a, b: ((x < a) | (x > b)).sum(1)
        reduced = np.delete(selected, np.flatnonzero(np.isin(selected, rate)))

        def sensitivity(v):
            return dict(
                median=float(np.median(v)),
                mean=float(np.mean(v)),
                maximum=float(max(v)),
            )

        diagnostics = dict(
            raw=sensitivity(nearest(raw, X)),
            scaled=sensitivity(dist),
            decorrelated=sensitivity(nearest(norm[:, selected], z[:, selected])),
            noTime=(
                sensitivity(nearest(norm[:, reduced], z[:, reduced]))
                if len(reduced)
                else None
            ),
            clipped=sensitivity(
                nearest(
                    prep.transform(np.clip(raw, q1, q9)),
                    prep.transform(np.clip(X, q1, q9)),
                )
            ),
            selected=[base.NAMES[i] for i in selected],
            constants=[base.NAMES[i] for i in np.flatnonzero(lo == hi)],
            cut=cut.tolist(),
        )
        return (
            states,
            dict(
                distance=dist,
                range=bounds(lo, hi),
                quantiles=bounds(q1, q9),
                missing=np.isnan(x).sum(1),
            ),
            diagnostics,
        )

    return evaluate


def ranking(scores, quality, pred, y, g):
    w, ids = draw(g)
    result = {}
    for k, peer in [("D2", "D3"), ("D3", "D2")]:
        p, d = pred[k]
        e = d != y
        u = -abs(p - 0.5)
        signals = dict(
            **scores,
            quality=quality,
            conflict=(d != pred[peer][1]).astype(float),
            margin=u,
            confidence=-np.maximum(p, 1 - p)
        )
        dist = scores["distance"]

        def gain(ix):
            return curve(e[ix], u[ix])["risk"][3] - curve(e[ix], dist[ix])["risk"][3]

        omit = [gain(g != v) for v in np.unique(g)]
        result[k] = dict(
            curves={key: curve(e, v) for key, v in signals.items()},
            errors=int(sum(e)),
            gain=gain(slice(None)),
            ci=ci(weighted80(e, u, w, ids) - weighted80(e, dist, w, ids)),
            omit=[min(omit), max(omit)],
        )
    return result
