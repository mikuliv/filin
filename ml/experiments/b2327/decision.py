"""Согласование без выбора одного элемента ничьей и аудит наблюдаемости."""

import math
from collections import Counter
from tools.vnext.telemetry import verify_digest
from tools.vnext.evidence import parse_time
from tools.vnext.context import stream_fitness
from ml.experiments.b1822.archive import reasons

HTTP = "http.request"
FLOW = "network.flow"
EPS = 8 * math.ulp(1.0)


def leaders(scores, tol=EPS):
    if (
        not math.isfinite(tol)
        or tol < 0
        or any(
            not isinstance(k, str)
            or not k
            or type(v) not in (int, float)
            or not 0 <= v <= 1
            for k, v in scores.items()
        )
    ):
        raise ValueError("invalid score")
    peak = max(scores.values(), default=0)
    return frozenset(k for k, v in scores.items() if peak - v <= tol)


def reconcile(left, right, tol=EPS):
    # None означает неприменимость, пустой словарь — явный отказ.
    try:
        a, b = (
            leaders(s, tol) if s is not None else frozenset() for s in (left, right)
        )
    except ValueError:
        return dict(state="processing_error", common=[], sets=[])
    common = a & b
    if not a and not b:
        state = "insufficient"
    elif left is None or right is None:
        state = "inapplicable"
    elif not a or not b:
        state = "abstain"
    elif not common:
        state = "disjoint"
    elif len(a) == len(b) == 1:
        state = "unique"
    elif a == b:
        state = "identical_tie"
    elif min(len(a), len(b)) == 1:
        state = "included"
    else:
        state = "overlap"
    return dict(state=state, common=sorted(common), sets=sorted([sorted(a), sorted(b)]))


def records(events):
    result = []
    for e in events:
        verify_digest(e)
        t = e["temporal"]
        p = e["payload"]
        fields = {
            HTTP: ("method", "status_code", "path"),
            FLOW: ("bytes", "packets", "connection_state"),
        }.get(e["event_type"], ())
        result.append(
            (
                e["event_type"],
                e["provenance"]["source_record_id"],
                t["ordering"]["sequence"],
                t["ordering"]["domain"],
                parse_time(t["event_timestamp"]),
                parse_time(t["ingest_timestamp"]),
                tuple(k for k in fields if p.get(k) is None),
            )
        )
    return result


def quality(
    items,
    window,
    *,
    states=None,
    drops=None,
    reported_events=None,
    closed=None,
    context=None,
    conflict=False,
    watermark=None
):
    start, end = map(parse_time, (window["start"], window["end"]))
    if start > end or any(
        v is not None and (type(v) != int or v < 0) for v in (drops, reported_events)
    ):
        raise ValueError("invalid window or counts")
    counts = Counter(r[0] for r in items)
    status = dict(states or {})
    for k in set(counts) | {HTTP, FLOW, "dns.query", "auth.attempt"}:
        status.setdefault(k, "observed" if counts[k] else "unknown")
    for k, v in status.items():
        if v not in {
            "observed",
            "unknown",
            "available",
            "absent",
            "partial",
            "loss",
            "corrupt",
            "inapplicable",
        }:
            raise ValueError("source")
        if v == "available":
            status[k] = "observed" if counts[k] else "empty"
        if v in {"absent", "inapplicable"} and counts[k]:
            conflict = True
    seq = sorted(set(r[2] for r in items))
    domains = set(r[3] for r in items)
    clock = bool(
        items
        and len(domains) == 1
        and window.get("ordering_domain") in domains
        and not domains.intersection({None, "", "unknown", "UNKNOWN"})
    )
    gaps = sum(b - a - 1 for a, b in zip(seq, seq[1:])) if clock else None
    if len(seq) != len(set((r[1], r[2]) for r in items)) and clock:
        conflict = True
    duplicates = len(items) - len(set(r[1] for r in items))
    missing = sorted(set((r[0], k) for r in items for k in r[6]))
    outside = sum(not start <= r[4] <= end for r in items)
    late = sum(r[5] > end for r in items)
    stream = Counter(
        stream_fitness(r[4].isoformat(), r[5].isoformat(), watermark, 10) for r in items
    )
    return dict(
        sources=status,
        counts=dict(counts),
        missing=missing,
        clock=clock,
        closed=closed,
        packetDrops=drops,
        eventDrops=reported_events,
        duplicates=duplicates,
        internalGaps=gaps,
        chronologyErrors=sum(r[5] < r[4] for r in items),
        normalization="normalized" if items else "unknown",
        outside=outside,
        afterEnd=late,
        stream=dict(stream),
        conflict=conflict,
        context=context,
        interval="unknown" if not outside else "invalid",
        integrity="verified" if items else "unknown",
    )


def blockers(q, needed):
    blocked = [
        k for k in needed if q["sources"].get(k) != "observed" or not q["counts"].get(k)
    ]
    blocked.extend(k + "." + field for k, field in q["missing"] if k in needed)
    for k in (
        "duplicates",
        "chronologyErrors",
        "outside",
        "packetDrops",
        "eventDrops",
        "conflict",
    ):
        if q[k]:
            blocked.append(k)
    # Разрыв общего счётчика не позволяет локализовать потерю в одном канале.
    if q["internalGaps"] and len(needed) > 1:
        blocked.append("internalGaps")
    if not q["clock"]:
        blocked.append("clock")
    if q["closed"] is not True:
        blocked.append("unconfirmed_end")
    if q["stream"].get("TOO_LATE"):
        blocked.append("late")
    return sorted(set(blocked))


def assess(t, q, domain, ml_conflict):
    match = reconcile(*t["component"])
    z = t["signals"]
    available = [k for k, v in t["groups"].items() if v == "AVAILABLE"]
    stage = t["stages"]["suspiciousness"]
    label = {"suspicious": 1, "benign_like": 0}.get(stage, -1)
    why = reasons(
        available, z["hypothesis_margin"], z["nearest_distance"], not match["common"]
    )
    r1 = label if not why else -1
    winner = match["common"][0] if match["state"] == "unique" else None
    combined = leaders(
        {v["taxonomy_node_id"]: v["support_score"] for v in t["hypotheses"]}
    )
    top = next(iter(combined)) if len(combined) == 1 else None
    r2 = r1 if winner and winner == top else -1
    required = [s for s in (HTTP, "auth.attempt") if s in t["sources"]] or [HTTP]
    if HTTP in required and FLOW in t["sources"]:
        required.append(FLOW)
    stop = blockers(q, required)
    for k in ("http_behavior_v1", "authentication_v1", "temporal_v1"):
        if k in available and not q.get("featureCoverage", {}).get(k):
            stop.append(k)
    if not available:
        stop.append("no_features")
    r3 = -1 if stop else r2
    r4 = r3 if domain in ("inside", "border") else -1
    evidence = {}
    for e in t["evidence"]:
        if (
            e["evidence_type"] != "feature"
            or e["source_feature"] == "prototype_distance"
        ):
            continue
        key = e["evidence_id"]
        if key in evidence and evidence[key] != e:
            raise ValueError("inconsistent evidence")
        evidence[key] = e
    related = [
        v for v in evidence.values() if winner and v["linked_hypothesis"] == winner
    ]
    support = sorted(e["evidence_id"] for e in related if e["direction"] == "supports")
    against = sorted(
        e["evidence_id"] for e in related if e["direction"] == "contradicts"
    )
    evidence_groups = {
        e["source_feature"].split(".")[0]
        for e in related
        if e["direction"] == "supports"
    }
    # Группы, производные от одного журнала, не подтверждают независимость.
    specific = (
        winner
        if r3 >= 0
        and len(evidence_groups) >= 2
        and isinstance(q["context"], dict)
        and q["context"].get("verified_hypothesis") == winner
        and q["context"].get("independent_ref")
        and q["context"]["independent_ref"] not in support
        and not against
        else None
    )
    observed = {
        k: v
        for k, v in q["counts"].items()
        if v
        and q["sources"][k] == "observed"
        and not any(s == k for s, _ in q["missing"])
    }
    return dict(
        decisions=[t["status"], r1, r2, r3, r4, -1 if ml_conflict else r4],
        agreement=match,
        quality=q,
        blocked=stop,
        description=observed,
        applicability=domain,
        deviation=z["nearest_distance"],
        profile="distant" if z["nearest_distance"] > 0.42 else "near",
        specific=specific,
        support=support,
        against=against,
        review=bool(specific and r4 == 1 and not ml_conflict),
        uncertainty=why,
        margin=z["hypothesis_margin"],
        constraints=dict(
            clockSync=t["clock"],
            independentContextMissing=not isinstance(q["context"], dict),
            verifiedCoverage=False,
        ),
        mlConflict=bool(ml_conflict),
        refs=t["refs"],
    )
