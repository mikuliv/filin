"""Эталоны без обучения новых моделей."""

from itertools import permutations
from datetime import datetime, timezone
from copy import deepcopy
import random
import pytest
import numpy as np
from ml.experiments.b2327.decision import (
    HTTP,
    FLOW,
    quality,
    records,
    assess,
    blockers,
    leaders,
    reconcile,
)
from ml.experiments.b2327.domain import draw, nearest, matrix, reference
from ml.experiments.b2327.study import matched, summarize, permutation
from ml.experiments.b2327.inputs import REPORT, DIR, read, inputs, check
from tools.vnext.detection import PrototypeDistanceDetector


def test_actual_tie():
    proto = PrototypeDistanceDetector.PROTOTYPES
    m = "benign.operations.monitoring"
    h = "malicious.command_and_control.beaconing"
    assert proto[m] == proto[h]
    pairs = [(m, 0.8), (h, 0.8), ("other", 0.1)]
    first = set()
    for order in permutations(pairs):
        p = dict(order)
        first.add(max(p, key=p.get))
        assert reconcile(p, {m: 1}) == reconcile({m: 1}, dict(pairs))
    assert first == {m, h}
    t = dict(
        component=[dict(pairs), {m: 1}],
        stages=dict(suspiciousness="benign_like"),
        reasons=["detector_disagreement"],
    )
    assert permutation(t) == (True, True)
    t["reasons"].append("low_hypothesis_margin")
    assert permutation(t) == (True, False)


def test_states():
    a, b, c = {"a": 1}, {"a": 1, "b": 1}, {"b": 1, "c": 1}
    for x, y, status in [
        (a, a, "unique"),
        (a, b, "included"),
        (b, b, "identical_tie"),
        (b, c, "overlap"),
        (a, c, "disjoint"),
        (a, None, "inapplicable"),
        (a, {}, "abstain"),
        ({}, {}, "insufficient"),
    ]:
        assert reconcile(x, y)["state"] == status
    for v in [np.nan, np.inf, -np.inf, 1.001, -1]:
        assert reconcile(a, {"b": v})["state"] == "processing_error"
    close = {"a": 0.5, "b": 0.5 + 2**-52}
    assert len(leaders(close)) == 2 and leaders(close, 0) == {"b"}


def test_random_permutations():
    rng = random.Random(2327)
    for _ in range(120):
        a, b = ({str(i): rng.randrange(10) / 10 for i in range(40)} for _ in range(2))
        assert reconcile(a, b) == reconcile(
            dict(rng.sample(list(b.items()), 40)), dict(rng.sample(list(a.items()), 40))
        )


def test_quality():
    ts = datetime.now(timezone.utc)
    w = dict(start=ts.isoformat(), end=ts.isoformat(), ordering_domain="utc")
    x = (FLOW, "one", 1, "utc", ts, ts, ())
    y = (HTTP, "two", 2, "utc", ts, ts, ())
    q = quality([x], w, closed=True, states={HTTP: "available", FLOW: "available"})
    assert q["sources"][HTTP] == "empty" and not blockers(q, [FLOW])
    assert blockers(q, [HTTP])
    assert quality([], w)["integrity"] == "unknown"
    assert blockers(quality([], w), [FLOW])
    assert quality([x, y], w) == quality([y, x], w)
    assert quality([x, x], w)["duplicates"] == 1
    assert quality([x, (*y[:2], 1, *y[3:])], w)["conflict"]
    assert not quality([x], dict(w, ordering_domain="unknown"))["clock"]
    assert quality([x], w, states={FLOW: "absent"})["conflict"]
    assert blockers(quality([x], w, closed=True, drops=1), [FLOW]) == ["packetDrops"]
    assert blockers(quality([x], w, closed=True, reported_events=2), [FLOW]) == [
        "eventDrops"
    ]
    with pytest.raises(ValueError):
        records([{"canonical_digest": "damaged"}])
    with pytest.raises(ValueError):
        quality([x], w, drops=-1)


def test_coordinates():
    assert nearest(np.array([[0, 0]]), np.array([[3, 4], [1, 1]]))[0] == pytest.approx(
        2**0.5
    )
    with pytest.raises(ValueError):
        nearest(np.zeros((1, 2)), np.zeros((2, 3)))
    with pytest.raises(ValueError):
        matrix([{"v": {"profile": 5}}])
    with pytest.raises(ValueError):
        reference([dict(index=1, phase="training")], [], {})
    with pytest.raises(ValueError):
        draw([1, 1])
    w, _ = draw([1, 1, 2])
    assert np.array_equal(
        w, np.random.default_rng(2327).multinomial(2, [0.5, 0.5], size=2000)
    )


def test_risk():
    y = np.array([0, 1, 0, 1])
    d = np.array([0, -1, 1, 1])
    s = np.arange(4)
    m = summarize(y, d, s)
    assert m["risk"] == 1 / 3 and m["positiveCoverage"] == 0.5 and m["missed"] == 1
    assert m["fullRecall"] == 0.5 and m["recall"] == 1
    assert summarize(y, np.full(4, -1), s)["risk"] is None
    assert summarize(np.zeros(4), np.zeros(4), s)["recall"] is None
    assert summarize(y, y, s)["selective"]["ap"] is None
    g = np.array([1, 1, 2, 2])
    assert matched(y, g, d, np.full(4, -1), s) is None
    assert matched(y, g, d, y, s)["gain"] == pytest.approx(1 / 3)


def test_B18():
    z = read(REPORT / "results.json")
    a = read(REPORT.parent / "b1822/results.json")["B18"]
    x = z["lab"]
    assert x["counts"]["sharedConflict"] == a["tieConflict"]
    assert x["methods"]["R1"]["accepted"] == a["tieAccepted"]
    assert x["methods"]["R0"]["accepted"] == a["policy"]["original"]
    for k, n in x["methods"]["R0"]["reasons"].items():
        assert a["matrix"][k][k] == n
    assert x["technical"]["prefix"]["detected"] == 0
    assert x["technical"]["delay"]["indicator"] > x["technical"]["delay"]["detected"]


def test_trace():
    if not (DIR / "lab-decisions.jsonl").exists():
        pytest.skip("требуется локальный архив")
    z = read(REPORT / "results.json")
    check(DIR / "lab-decisions.jsonl", z["lab"]["trace"])
    x = next(inputs("lab"))
    t = x["trace"]
    q = quality(records(x["events"]), t["time"], closed=True)
    q["featureCoverage"] = {k: v == "AVAILABLE" for k, v in t["groups"].items()}
    d = assess(t, q, "inside", False)
    other = deepcopy(t)
    other["evidence"] = list(reversed(t["evidence"])) * 2
    other["hypotheses"].reverse()
    other["component"].reverse()
    assert assess(other, q, "inside", False) == d
    assert d["description"] and not d["specific"]
    q["featureCoverage"]["http_behavior_v1"] = False
    assert "http_behavior_v1" in assess(t, q, "inside", False)["blocked"]
