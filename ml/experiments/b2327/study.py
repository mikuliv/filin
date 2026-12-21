"""Сравнение фиксированных решений и контролируемые потери."""

import json, time, psutil
from collections import Counter, defaultdict
from datetime import timedelta
import numpy as np
from ml.experiments.b1317.audit import metrics, ratio
from ml.experiments.b1317.study import frozen, predict
from ml.experiments.b1822.risk import curve, ci
from .inputs import DIR, REPORT, OUT, inputs, read, save, rows, sha, ROOT, check
from .decision import HTTP, FLOW, quality, records, blockers, assess, reconcile
from .domain import reference, ranking, draw, paired


def faults(row, items):
    n = len(items)
    length = max(1, n // 4)
    mid = (n - length) // 2
    variants = {
        "original": items,
        "middle": items[:mid] + items[mid + length :],
        "prefix": items[length:],
        "suffix": items[:-length],
        "duplicate": items + items[:1],
    }
    for k, v in row["loss"].items():
        variants[k] = [items[i] for i in v["indices"]]
    delayed = items.copy()
    delayed[0] = (*items[0][:5], items[0][5] + timedelta(seconds=30), items[0][6])
    variants["delay"] = delayed
    original = quality(items, row["trace"]["time"], closed=True, drops=row["drops"])
    baseline = set(blockers(original, [HTTP, FLOW]))
    for k, subset in variants.items():
        q = quality(subset, row["trace"]["time"], closed=True, drops=row["drops"])
        yield k, dict(
            n=1,
            altered=int(subset != items),
            missingHTTP=int(HTTP not in q["counts"]),
            missingFlow=int(FLOW not in q["counts"]),
            gap=int(bool(q["internalGaps"])),
            late=int(bool(q["afterEnd"])),
            duplicate=int(bool(q["duplicates"])),
            blockedJoint=int(bool(blockers(q, [HTTP, FLOW]))),
            blockedHTTP=int(bool(blockers(q, [HTTP]))),
            blockedFlow=int(bool(blockers(q, [FLOW]))),
            detected=int(bool(set(blockers(q, [HTTP, FLOW])) - baseline)),
            indicator=int(
                bool(
                    q["internalGaps"]
                    or q["afterEnd"]
                    or q["duplicates"]
                    or HTTP not in q["counts"]
                    or FLOW not in q["counts"]
                )
            ),
        )


def summarize(y, d, s):
    m = metrics(y, -s, d, False)
    for key in ["roc", "ap", "pr"]:
        m.pop(key, None)
    take = d != -1
    m.update(
        accepted=int(sum(take)),
        missed=int(sum((y == 1) & (d != 1))),
        errors=m["fp"] + m["fn"],
        positiveCoverage=ratio(sum(take & (y == 1)), sum(y == 1)),
        negativeCoverage=ratio(sum(take & (y == 0)), sum(y == 0)),
        fullFPR=ratio(m["fp"], sum(y == 0)),
        fullRecall=ratio(m["tp"], sum(y == 1)),
        correctAll=(m["tp"] + m["tn"]) / len(y),
    )
    if m["tp"] + m["fn"]:
        m["positiveF1"] = ratio(2 * m["tp"], 2 * m["tp"] + m["fp"] + m["fn"])
    if take.any():
        m["selective"] = curve(y[take] != d[take], s[take])
    return m


def matched(y, g, d1, d2, s):
    # Меньшая из доступных долей пересчитывается внутри каждого повтора.
    w, ids = draw(g)

    def contrast(weights):
        def path(d):
            ix = d != -1
            _, j = np.unique(s[ix], return_inverse=True)
            n = np.bincount(j, weights=weights[ix])
            e = np.bincount(j, weights=weights[ix] * (d[ix] != y[ix]))
            return np.r_[0, n.cumsum()], np.r_[0, e.cumsum()]

        a, b = path(d1), path(d2)
        n = min(a[0][-1], b[0][-1])
        return (np.interp(n, *a) - np.interp(n, *b)) / n if n else None

    count = min(sum(d1 != -1), sum(d2 != -1))
    if not count:
        return None
    loo = [contrast(g != k) for k in set(g)]
    valid = [v for v in loo if v is not None]
    return dict(
        n=int(count),
        gain=float(contrast(np.ones(len(y)))),
        ci=ci([contrast(v[ids]) for v in w]),
        omit=[min(valid), max(valid)] if valid else None,
    )


def permutation(t):
    from itertools import product, permutations
    from .decision import leaders

    # Для max важен только первый из лидеров. Перебираем все порядки лидеров,
    # остальные позиции не меняют исход сравнения.
    options = []
    for scores in t["component"]:
        tied = leaders(scores, 0)
        options.append(
            [
                dict(
                    [(k, scores[k]) for k in order]
                    + [(k, v) for k, v in scores.items() if k not in tied]
                )
                for order in permutations(sorted(tied))
            ]
        )
    expected = reconcile(*t["component"])
    conflict = set()
    for a, b in product(*options):
        if reconcile(a, b) != expected or reconcile(b, a) != expected:
            raise ValueError("order")
        conflict.add(max(a, key=a.get) != max(b, key=b.get))
    eligible = t["stages"]["suspiciousness"] != "insufficient_evidence" and not set(
        t["reasons"]
    ) - {"detector_disagreement"}
    return len(conflict) > 1, eligible and len(conflict) > 1


def evaluate(name, data, models, domain):
    y = np.array([x["y"] for x in data])
    g = np.array([x["group"] for x in data])
    states, scores, sens = domain(data)
    pred, _ = predict(models, data)
    a, b = pred["D2"][1], pred["D3"][1]
    out = dict(
        n=len(data),
        groups=len(set(g)),
        positive=int(y.sum()),
        sensitivity=sens,
        states=dict(Counter(states.tolist())),
        methods={},
        outsideRange=int(sum(scores["range"] > 0)),
    )
    quality_flags = []
    labels = []
    margins = []
    counts = Counter()
    cases = Counter()
    defects = defaultdict(Counter)
    if name != "B7":
        with (DIR / (name + "-decisions.jsonl")).open(
            "w", encoding="utf8", newline="\n"
        ) as f:
            for i, x in enumerate(data):
                t = x["trace"]
                items = records(x["events"])
                q = quality(
                    items,
                    t["time"],
                    closed=True,
                    drops=x.get("drops"),
                    context=t["context"],
                )
                if name == "lab":
                    for k, v in faults(x, items):
                        defects[k].update(v)
                q["featureCoverage"] = {
                    k: v == "AVAILABLE" for k, v in t["groups"].items()
                }
                report = assess(t, q, str(states[i]), a[i] != b[i])
                d = report["decisions"]
                labels.append(d)
                margins.append(t["signals"]["hypothesis_margin"])
                quality_flags.append(bool(report["blocked"]) or x["q"]["flag"])
                cases[report["agreement"]["state"]] += 1
                exact = reconcile(*t["component"], 0)
                by_order, decision_change = permutation(t)
                counts.update(
                    orderSensitive=int(by_order),
                    decisionChange=int(decision_change),
                    exactDifference=int(exact != report["agreement"]),
                    sharedConflict=int(
                        bool(exact["common"]) and t["signals"]["detector_disagreement"]
                    ),
                    conflict=int(t["signals"]["detector_disagreement"]),
                    described=int(bool(report["description"])),
                    describedRejected=int(bool(report["description"]) and d[2] == -1),
                    specific=int(bool(report["specific"])),
                    review=int(report["review"]),
                    unsupported=int(
                        d[2] != -1 and report["agreement"]["state"] != "unique"
                    ),
                    missingDNS=int("dns.query" not in q["counts"]),
                    missingAuth=int("auth.attempt" not in q["counts"]),
                    sourceConflict=int(q["conflict"]),
                    ambiguousR1=int(d[1] != -1 and d[2] == -1),
                )
                report.update(
                    classScores=dict(
                        D2=float(pred["D2"][0][i]), D3=float(pred["D3"][0][i])
                    ),
                    observedFeatures=x["v"],
                    observation=x["id"],
                    domainScores={k: float(v[i]) for k, v in scores.items()},
                    methods=["heuristic", "prototype", "D2", "D3"],
                )
                f.write(
                    json.dumps(
                        report, sort_keys=True, allow_nan=False, ensure_ascii=False
                    )
                    + "\n"
                )
        out["trace"] = sha(DIR / (name + "-decisions.jsonl"))
        out.update(
            cases=dict(cases),
            counts=dict(counts),
            technical={k: dict(v) for k, v in defects.items()},
        )
        decisions = np.asarray(labels).T
        s = -np.asarray(margins)
        for j, d in enumerate(decisions):
            m = summarize(y, d, s)
            if j:
                diff = (d != -1).astype(int) - (decisions[j - 1] != -1)
                m["coverageChangeCI"] = paired(diff, g)
                m["pairedRisk"] = matched(y, g, decisions[j - 1], d, s)
            out["methods"]["R" + str(j)] = m
        out["methods"]["R0"]["reasons"] = dict(
            Counter(r for x in data for r in x["trace"]["reasons"])
        )
    else:
        quality_flags = [x["q"]["flag"] for x in data]
    for k in ("D2", "D3"):
        p, d = pred[k]
        out["methods"][k] = summarize(y, d, -abs(p - 0.5))
        out[k + "byState"] = {
            v: dict(n=int(sum(states == v)), errors=int(sum((states == v) & (d != y))))
            for v in sorted(set(states.tolist()))
        }
    out["ranking"] = ranking(scores, np.array(quality_flags, float), pred, y, g)
    out["gated"] = {
        k: summarize(
            y,
            np.where(np.isin(states, ["inside", "border"]), pred[k][1], -1),
            -abs(pred[k][0] - 0.5),
        )
        for k in ("D2", "D3")
    }
    return out


def main():
    t = time.monotonic()
    result = read(OUT / "results.json")
    check(ROOT / "predictions.json", result["predictions"])
    prev = {x["id"]: x for x in read(ROOT / "predictions.json")}
    train, cal = [], []
    for x in rows():
        if x["phase"] == "training":
            train.append(x)
        if x["phase"] == "calibration":
            cal.append(x)
    models = frozen()
    domain = reference(train, cal, models)
    out = dict(
        protocol=sha(REPORT / "protocol.json"), train=len(train), calibration=len(cal)
    )
    import hashlib

    path = OUT.parent / "detection-b47-results.json"
    digest = hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    if digest != read(OUT / "audit.json")["inputs"][path.as_posix()]:
        raise ValueError("B7 hash")
    historical = read(path)
    history = historical["holdout_rows"]
    if historical["holdout"]["C0"]["tn"] != len(history) or any(
        set(x["quality"]["sources"]) != {HTTP, FLOW} for x in history
    ):
        raise ValueError("B7 schema")
    for name in ("lab", "sim", "B7"):
        if name == "B7":
            data = [
                dict(
                    v=dict(x["values"], dns_negative=None, auth_failure=None),
                    q=x["quality"],
                    group=x["group"],
                    y=0,
                )
                for x in history
            ]
        else:
            data = list(inputs(name))
            for x in data:
                if (
                    x["trace"]["status"] != prev[x["id"]]["pred"]["D1"][1]
                    or prev[x["id"]]["y"] != x["y"]
                ):
                    raise ValueError("B17")
        out[name] = evaluate(name, data, models, domain)
        del data
        print(name, time.monotonic() - t, flush=True)
    path = REPORT / "results.json"
    if path.exists() and read(path) != out:
        raise ValueError("results changed")
    save(path, out)
    print("peak", psutil.Process().memory_info().peak_wset)


if __name__ == "__main__":
    main()
