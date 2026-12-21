"""Сопоставление на одних и тех же окнах без обучения."""

import numpy as np
from ml.experiments.b1317.study import OLD, frozen, predict, base, read, sha
from ml.experiments.b1317.legacy import legacy, old
from ml.experiments.b2327.domain import reference
from ml.experiments.b2327.decision import assess, quality, records, blockers, HTTP, FLOW
from .leaf import PLAN, Path, require


def models():
    for p, h in PLAN["config"].items():
        require(sha(Path(p)) == h, "config")
    for name, h in PLAN["models"].items():
        require(sha(OLD / name) == h, "model")
    require(
        list(base.NAMES) == PLAN["features"] and list(base.COMPACT) == PLAN["compact"],
        "order",
    )
    ml, hist = frozen(), legacy()
    require(hist["C5"][1] == PLAN["legacy"], "legacy order")
    for m, n in [(ml["D2"], 15), (ml["D3"], 15), (ml["D4"], 5), (hist["C5"][0], 139)]:
        prep = m[0]
        require(
            prep.n_features_in_ == n
            and prep[0].strategy == "median"
            and prep[0].keep_empty_features
            and type(prep[1]).__name__ == "StandardScaler",
            "preprocessing",
        )
    parts = {"training": [], "calibration": []}
    for name, h in PLAN["reference"].items():
        p = OLD / name / "vectors.json"
        require(sha(p) == h, "reference")
        phase, _ = name.split("-")
        parts[phase].extend(
            dict(v=x["v"], index=name, digest=x["digest"], phase=phase)
            for x in read(p)["rows"]
        )
    return ml, hist, reference(parts["training"], parts["calibration"], ml)


def decision(score, status, why=()):
    require(status in (-1, 0, 1) and np.isfinite(score), "prediction")
    return dict(
        score=float(score),
        state={-1: "abstain", 0: "negative", 1: "positive"}[status],
        reasons=sorted(set(why)) if status == -1 else [],
    )


def evaluate(data, inventory):
    ml, hist, domain = models()
    require(all(list(x["v"]) == PLAN["features"] for x in data), "order")
    pred, _ = predict(ml, data)
    states, scores, diag = domain(data)
    full = [x for x in data if x["x"] is not None]
    c5 = iter(zip(*old.predict(hist, full, "C5"), strict=True)) if full else iter([])
    out = []
    for j, x in enumerate(data):
        t = x["trace"]
        q = quality(
            records(x["events"]),
            t["time"],
            closed=True,
            drops=inventory[x["info"]["run"]]["source"]["quality"]["drops"],
        )
        q["featureCoverage"] = {k: v == "AVAILABLE" for k, v in t["groups"].items()}
        r = assess(t, q, str(states[j]), pred["D2"][1][j] != pred["D3"][1][j])
        scoreset = {k: decision(s[j], d[j]) for k, (s, d) in pred.items()}
        why = t["reasons"] + (
            ["insufficient_evidence"]
            if t["stages"]["suspiciousness"] == "insufficient_evidence"
            else []
        )
        scoreset["D1"] = scoreset["R0"] = decision(
            x["native"][0], r["decisions"][0], why
        )
        reasons = r["uncertainty"] + (
            ["insufficient_evidence"] if "insufficient_evidence" in why else []
        )
        if r["agreement"]["state"] != "unique":
            reasons.append("no_unique_leader")
        elif r["decisions"][1] != -1 and r["decisions"][2] == -1:
            reasons.append("combined_leader")
        for k in (2, 3):
            scoreset["R" + str(k)] = decision(
                x["native"][0],
                r["decisions"][k],
                reasons + (r["blocked"] if k == 3 else []),
            )
        scoreset["C5-R"] = (
            decision(*next(c5))
            if x["x"] is not None
            else dict(score=None, state="inapplicable", reasons=["no_complete_flow"])
        )
        out.append(
            dict(
                id=x["info"]["id"],
                evidenceState=t["stages"]["suspiciousness"],
                nativeSignals=t["signals"],
                methods=scoreset,
                domainScores={k: float(v[j]) for k, v in scores.items()},
                diagnostics={k: v for k, v in r.items() if k != "decisions"},
            )
        )
    return out, dict(cut=diag["cut"], constants=diag["constants"])


def losses(data, inventory):
    # По одной станции целиком. Номера присвоены в неповреждённой проекции.
    result = {}
    for run in inventory:
        for i in "01":
            rows = [
                x
                for x in data
                if x["info"]["kind"] == "uid"
                and x["info"]["run"] == run
                and x["info"]["sensor"] == i
            ]
            items = sorted(
                [v for x in rows for v in records(x["events"])], key=lambda v: v[4]
            )
            items = [(*v[:2], j, *v[3:]) for j, v in enumerate(items)]
            src = inventory[run]["source"]
            window = dict(
                start=src["start"], end=src["end"], ordering_domain=items[0][3]
            )
            n = len(items) // 4
            expected = inventory[run]["records"]
            dns = expected.get("loop" + i)
            app = expected["app0"] + expected["app1"]
            other = expected["http" + str(1 - int(i))]

            def test(sub, d=dns, a=app):
                q = quality(sub, window, closed=True, drops=src["quality"]["drops"])
                return dict(
                    b25=blockers(q, [HTTP, FLOW]),
                    serverMismatch=a is not None
                    and q["counts"].get(HTTP, 0) + other != a,
                    appMissing=a is None,
                    dnsMissing=dns is not None and not d,
                    projectionMismatch=len(sub)
                    != expected["http" + i] + expected["conn" + i],
                )

            result[run + "/" + i] = dict(
                clean=test(items),
                start=test(items[n:]),
                end=test(items[:-n]),
                middle=test(items[: 2 * n] + items[3 * n :]),
                partialHttp=test(
                    [x for k, x in enumerate(items) if x[0] != HTTP or k % 2]
                ),
                single=test(items[:2] + items[3:]),
                app=test(items, a=None),
                dns=test(items, d=None) if dns else None,
            )
    return result
