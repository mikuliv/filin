"""Независимые эталоны и сверка сохранённых результатов."""

import json, math, xml.etree.ElementTree as ET
import numpy as np
import pytest
from ml.experiments.b1822.archive import (
    DOC,
    ROOT,
    OUT,
    REASONS,
    reasons,
    check,
    sha,
    read,
    verified,
    DEST,
    degrade,
)
from ml.experiments.b1822.analysis import FIELDS, split_check, base, frozen
from ml.experiments.b1822.risk import curve, draw, weighted80, paired, gap
from ml.experiments.b1822.publish import tables, chart
from ml.experiments.b1317.audit import metrics


def test_thresholds():
    assert reasons([], 0, None, True) == REASONS
    assert reasons(["http_behavior_v1"], 0.12, 0.42, False) == []
    assert reasons(["authentication_v1"], 0.119, 0.421, False) == REASONS[1:3]


def test_linear():
    b = read(DOC / "results.json")["B19"]
    assert (
        list(FIELDS) == b["features"] == read(OUT.parent / "b812-lock.json")["features"]
    )
    for pair in b["pairs"]:
        assert pair["case"]["group"] != pair["control"]["group"]
        for k, x in [(True, pair["case"]), (False, pair["control"])]:
            assert (x["p"] >= 0.5) == k
            for j, f in enumerate(FIELDS):
                v = x["v"][f]
                if v is None:
                    v = b["median"][j]
                term = (v - b["mean"][j]) / b["scale"][j] * b["coef"][j]
                assert term == pytest.approx(x["terms"][j])
            assert 1 / (
                1 + math.exp(-b["intercept"] - sum(x["terms"]))
            ) == pytest.approx(x["p"])
    assert len(b["pairs"]) == 7


def test_reject():
    x = metrics([0, 0], [0.1, 0.2], [-1, -1])
    assert x["recall"] is x["risk"] is x["fpr"] is None and x["coverage"] == 0
    y = metrics([0, 0, 0], [0.1, 0.2, 0.9], [0, -1, 1])
    assert y["coverage"] == 2 / 3 and y["risk"] == y["fpr"] == 0.5
    with pytest.raises(ValueError):
        gap(0, 1, False)


def test_risk():
    a = curve([0, 0], [1, 1])
    assert a["ap"] is a["roc"] is None and a["aurc"] == 0
    a = curve([1, 0], [0.5, 0.5])
    assert a["aurc"] == a["ap"] == 0.5
    assert a["risk"] == pytest.approx([0.5] * 8)
    a = curve([0, 1, 0, 1], [1, 2, 3, 4])
    assert a["aurc"] == pytest.approx((0.5 + 1 / 3 + 0.5) / 4)
    assert a["ap"] == pytest.approx((1 + 2 / 3) / 2)
    assert a["risk"][3] == pytest.approx(1.2 / 3.2)
    with pytest.raises(ValueError):
        curve([0], [np.nan])


def test_group():
    g = np.array([1, 1, 2, 2, 3, 3])
    with pytest.raises(ValueError):
        split_check(g, [0], [1])
    with pytest.raises(ValueError):
        draw([1, 1])
    w, ids = draw(g)
    assert np.array_equal(w, draw(g)[0])
    assert paired(np.ones(6), g) == [1, 1]
    e = np.array([0, 1, 0, 1, 1, 1])
    s = np.array([1, 1, 2, 3, 4, 4])
    boot = weighted80(e, s, w, ids)
    for i in range(12):
        ix = np.repeat(np.arange(len(g)), w[i, ids])
        assert boot[i] == pytest.approx(curve(e[ix], s[ix])["risk"][3])


def test_tamper(tmp_path):
    p = tmp_path / "test"
    p.write_bytes(b"a")
    h = sha(p)
    p.write_bytes(b"b")
    with pytest.raises(ValueError):
        check(p, h)


def test_outputs():
    r = read(DOC / "results.json")
    for fn, name in [(tables, "tables.md"), (chart, "summary.svg")]:
        assert (
            fn(r)
            == fn(read(DOC / "results.json"))
            == (DOC / name).read_text(encoding="utf8")
        )
    ET.fromstring(chart(r))
    for source in ["lab", "sim", "B7"]:
        for k, v in r[source]["risk"].items():
            assert v["caught"] + v["bothWrong"] == v["errors"]
            for score in v["scores"].values():
                assert score["risk"][-1] == pytest.approx(v["errors"] / v["n"])
    assert sum(r["B18"]["combinations"].values()) == 2980


def test_archive():
    if not (DEST / "lab.manifest").exists():
        pytest.skip("локальный архив")
    r = read(DOC / "results.json")
    for name in ("lab", "sim"):
        check(verified(name), r["archive"][name])
    prev = read(ROOT / "predictions.json")[960:]
    assert len(prev) == 2980 and len(set(x["group"] for x in prev)) == 149
    assert all(x["pred"]["D1"][1] == -1 for x in prev)
    for k, n in zip(("D2", "D3", "D4", "D5"), (7, 149, 357, 1333)):
        assert sum(x["pred"][k][1] for x in prev) == n == r["lab"]["metrics"][k]["fp"]
    with verified("lab").open(encoding="utf8") as f:
        for i, s in enumerate(f):
            x = json.loads(s)
            assert x["id"] == prev[i]["id"]
            assert x["trace"]["reasons"]
            assert set(x["loss"]["50"]["indices"]) <= set(x["loss"]["5"]["indices"])
    assert i == 2979


def test_time_strata():
    groups = read(DOC / "results.json")["conditions"]["duration"]
    assert sum(x["n"] for x in groups.values()) == 2980
    assert all(k.isdigit() for k in groups)
