"""Сверка зафиксированных данных без загрузки объектов моделей."""

from pathlib import Path
import json, hashlib
from collections import Counter, defaultdict
import numpy as np
from sklearn import metrics as sk

DOC = Path("docs/research")
OUT = DOC / "b1317"
ROOT = Path("../Filin-Experiments/B1317")
OLD = Path("../Filin/.filin-engineering/b812")


def read(p):
    return json.loads(p.read_bytes())


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def save(p, obj):
    p.write_text(
        json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2)
        + "\n",
        encoding="utf8",
        newline="\n",
    )


def ratio(x, y):
    return float(x / y) if y else None


def curve(error, unc):
    e, u = np.asarray(error), np.asarray(unc, float)
    if not len(e) or not np.isfinite(u).all():
        raise ValueError("scores")
    _, idx, n = np.unique(u, return_inverse=True, return_counts=True)
    cum = np.bincount(idx, weights=e).cumsum()
    stops = n.cumsum()
    return dict(
        aurc=float(np.average(cum / stops, weights=n)),
        risk80=float(
            np.interp(0.8 * len(e), np.r_[0, stops], np.r_[0, cum]) / (0.8 * len(e))
        ),
    )


def metrics(y, p, d, prob=True):
    y, p, d = map(np.asarray, (y, p, d))
    if (
        not len(y)
        or y.shape != d.shape
        or p.shape != y.shape
        or not set(y) <= {0, 1}
        or not set(d) <= {0, 1, -1}
    ):
        raise ValueError("invalid labels")
    take = d != -1
    a, b, s = y[take], d[take], p[take].astype(float)
    if not np.isfinite(s).all():
        raise ValueError("score")
    tn, fp, fn, tp = (
        map(int, sk.confusion_matrix(a, b, labels=[0, 1]).ravel())
        if len(a)
        else (0,) * 4
    )
    out = dict(
        n=len(y),
        tp=tp,
        tn=tn,
        fp=fp,
        fn=fn,
        abstain=len(y) - len(a),
        coverage=len(a) / len(y),
        risk=ratio(fp + fn, len(a)),
        fpr=ratio(fp, tn + fp),
        specificity=ratio(tn, tn + fp),
        recall=ratio(tp, tp + fn),
        fnr=ratio(fn, tp + fn),
        precision=ratio(tp, tp + fp) if tp + fn else None,
    )
    if len(set(a)) == 2:
        pr, re, _ = sk.precision_recall_curve(a, s)
        out.update(
            f1=sk.f1_score(a, b, average="macro"),
            weighted=sk.f1_score(a, b, average="weighted"),
            balanced=sk.balanced_accuracy_score(a, b),
            mcc=sk.matthews_corrcoef(a, b) if len(set(b)) == 2 else None,
            roc=sk.roc_auc_score(a, s),
            ap=sk.average_precision_score(a, s),
            pr=sk.auc(re, pr),
        )
    if prob and len(a):
        if min(s) < 0 or max(s) > 1:
            raise ValueError("probability")
        out.update(
            brier=float(np.mean((s - a) ** 2)),
            nll=sk.log_loss(a, s, labels=[0, 1]),
            **curve(a != b, np.minimum(s, 1 - s)),
        )
    return out


def check(p, digest):
    if sha(p) != digest:
        raise ValueError(str(p))


def rows():
    a = read(DOC / "b812-results.json")
    lock = read(DOC / "b812-lock.json")
    assert (
        hashlib.sha256(
            (DOC / "b812-lock.json").read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        == a["opened"]["lock"]
    )
    for f, v in lock["checks"].items():
        check(OLD / f, v)
    check(OLD / "reconstructed.joblib", lock["history"])
    manifests = {
        **lock["groups"],
        **{f"holdout-{i:03}": v for i, v in enumerate(a["opened"]["test"])},
    }
    for name, v in sorted(manifests.items()):
        path = OLD / name
        check(path / "complete.json", v)
        meta = read(path / "complete.json")
        for f, h in meta["files"].items():
            check(path / "data" / f, h)
        for i, (r, y) in enumerate(
            zip(
                read(path / "vectors.json")["rows"],
                read(path / "data/truth.json"),
                strict=True,
            )
        ):
            yield dict(**r, **meta["plan"], y=y, raw=meta["files"][f"{i}.json"])


def overlaps(data, key):
    owners = defaultdict(set)
    for x in data:
        if x.get(key):
            owners[x[key]].add(x["split"])
    return sum(len(x) > 1 for x in owners.values())


def audit():
    a = read(DOC / "b812-results.json")
    h = a["holdout"]
    b = read(DOC / "detection-b-results.json")
    c = read(DOC / "detection-b47-results.json")
    data = list(rows())
    hold = [x for x in data if x["phase"] == "holdout"]
    assert [x["raw"] for x in hold] == h["raw"] and [x["y"] for x in hold] == h["y"]
    from datetime import datetime

    ordered = sorted(data, key=lambda x: x["start"])
    assert all(
        datetime.fromisoformat(x["end"]) < datetime.fromisoformat(z["start"])
        for x, z in zip(ordered, ordered[1:])
    )
    folds = a["oof"]["folds"]
    train = sorted(
        [x for x in data if x["phase"] == "training"], key=lambda x: x["index"]
    )
    assert all(
        not set(f["fit"]) & set(f["test"])
        and set(f["fit"] + f["test"]) == set(x["index"] for x in train)
        for f in folds
    )
    assert Counter(i for f in folds for i in f["test"]) == Counter(
        set(x["index"] for x in train)
    )
    assert (
        sum((p >= 0.5) != x["y"] for p, x in zip(a["oof"]["p"], train, strict=True))
        == 187
    )
    inv = c["inventory"] + [dict(x, split="holdout") for x in c["holdout_rows"]]
    files = (
        [
            DOC / (n + ".md")
            for n in (
                "filin-detection-intelligence-b",
                "filin-detection-robustness-b47",
                "filin-generalization-reliability-b812",
            )
        ]
        + [
            DOC / (n + ".json")
            for n in (
                "detection-b-results",
                "detection-b47-protocol",
                "detection-b47-results",
                "detection-b47-lock",
                "b812-design",
                "b812-design-v1.1",
                "b812-lock",
                "b812-results",
            )
        ]
        + [
            Path("ml/experiments") / (n + ".py")
            for n in "detection_b campaign_b47 behavior_b47 evaluate_b47 campaign_b812 reliability_b812 shift_b812 study_b812".split()
        ]
    )
    assert (
        read(OLD / "reconstructed.json")["fingerprints"]
        == read(DOC / "detection-b47-lock.json")["models"]
    )
    assert [x["y"] for x in hold] == h["y"]
    out = dict(
        inputs={
            p.as_posix(): hashlib.sha256(
                p.read_bytes().replace(b"\r\n", b"\n")
            ).hexdigest()
            for p in files
        },
        counts=[len(inv), len(data), sum(g["completed"] for g in a["docker"])],
        B1={
            k: metrics(
                [x["y"] for x in b["windows"]],
                v["score"],
                v["decision"],
                v["kind"] == "probability",
            )
            for k, v in b["predictions"].items()
        },
        B47={
            k: metrics([0] * len(v["scores"]), v["scores"], v["decisions"], False)
            for k, v in c["holdout"].items()
        },
        overlaps={
            key: overlaps(inv, key)
            for key in ["pcap", "session", "event_digest", "group", "bundle"]
        },
        unique={
            k: len(set(x[k] for x in data)) for k in ["raw", "digest", "seed", "index"]
        },
        positives=sum(x["y"] for x in data),
        order=sorted(hold[0]["x"]),
        always_missing=[
            k for k in sorted(hold[0]["x"]) if all(x["x"][k] is None for x in hold)
        ],
        B12={
            k: metrics(
                h["y"], p, d, k in ["D2", "D3", "D4", "D6", "C5-R", "C6-R", "C9-R"]
            )
            for k, (p, d) in h["predictions"].items()
        },
        proxies={
            k: sk.roc_auc_score(h["y"], [x["v"][k] for x in hold])
            for k in hold[0]["v"]
            if all(x["v"][k] != None for x in hold)
        },
        differences={},
    )
    for k, v in out["B12"].items():
        for f, val in v.items():
            old = h["metrics"][k].get(f)
            if val != None and old != None and abs(val - old) > 1e-8:
                out["differences"][k + "." + f] = [old, val]
    print(
        out["unique"],
        out["overlaps"],
        len(out["always_missing"]),
        out["proxies"],
        str(out["differences"])[:300],
    )
    save(OUT / "audit.json", out)


if __name__ == "__main__":
    audit()
