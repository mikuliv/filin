from collections import Counter, defaultdict
from math import comb


def ratio(n, d):
    return n / d if d else None


def candidates(left, right, ordered=False):
    if ordered and left == right:
        return [{i} for i in range(len(left))]
    bykey = defaultdict(set)
    for i, k in enumerate(right):
        bykey[k].add(i)
    return [bykey[k] for k in left]


def pairs(truth, pred):
    groups = Counter(truth.values())
    assigned = {k: v for k, v in pred.items() if v is not None and k in truth}
    counts = Counter(assigned.values())
    cells = Counter((truth[k], v) for k, v in assigned.items())
    total = lambda c: sum(comb(n, 2) for n in c.values())
    t, p, tp = total(groups), total(counts), total(cells)
    bad = {g for g, n in Counter(g for _, g in cells).items() if n > 1}
    split = {u for u, n in Counter(u for u, _ in cells).items() if n > 1}
    exact = sum(n == counts[g] == groups[u] for (u, g), n in cells.items())
    wrong = sum(n for g, n in counts.items() if g in bad)
    return dict(
        events=len(truth),
        assigned=len(assigned),
        coverage=ratio(len(assigned), len(truth)),
        groups=len(counts),
        units=len(groups),
        tp=tp,
        fp=p - tp,
        fn=t - tp,
        precision=ratio(tp, p),
        recall=ratio(tp, t),
        f1=ratio(2 * tp, p + t),
        falseMerge=ratio(p - tp, p),
        falseSplit=ratio(t - tp, t),
        mixed=len(bad),
        split=len(split),
        complete=exact,
        mixedEvents=wrong,
        pureEvents=len(assigned) - wrong,
    )


def rates(states, hours):
    if hours <= 0:
        raise ValueError("duration")
    c = Counter(states)
    pos = c["positive"]
    a = pos + c["negative"]
    n = sum(c.values())
    return dict(
        n=n,
        states={
            k: c[k]
            for k in ("positive", "negative", "abstain", "inapplicable", "error")
        },
        accepted=a,
        coverage=ratio(a, n),
        conditionalFPR=ratio(pos, a),
        positiveRate=ratio(pos, n),
        perHour=pos / hours if a else None,
        attackRecall=None,
    )


def exposure(windows):
    return Counter(k for w in windows for k in set(w))
