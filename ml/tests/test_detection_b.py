from copy import deepcopy
from pathlib import Path

import numpy as np
import pytest

from ml.experiments import detection_b as b

RESULT = Path(__file__).resolve().parents[2] / "docs/research/detection-b-results.json"


def test_hand_calculated_policy():
    # Две тревоги, один отказ в положительном классе и один верный отрицательный ответ.
    r = b.classify([0, 0, 1, 1], [.2, .7, .4, .8], [0, 1, -1, 1])
    assert r["confusion"] == [1, 1, 1, 1]
    assert r["coverage"] == .75 and r["risk"] == pytest.approx(1/3)
    assert r["f1"] == .5 and r["fpr"] == .5
    assert r["ap"] == pytest.approx((1+2/3)/2)
    assert b.classify([1, 0], [.2, .2], [-1, -1])["risk"] is None


def test_calibration_reference():
    r = b.calibration(np.array([0, 1]), np.array([.25, .75]), np.array([False, True]))
    assert r["brier"] == .0625 and r["ece"] == .25
    assert r["nll"] == pytest.approx(-np.log(.75))
    assert r["curve"][2]["coverage"] == 0
    assert r["curve"][2]["false_accept"] == 0


@pytest.mark.parametrize("p", [-.01, np.inf, np.nan, 1.01])
def test_bad_probability(p):
    with pytest.raises(ValueError):
        b.probability([p])


def test_training_only_and_reload(tmp_path):
    x = np.array([[1., np.nan], [3., 2.], [5., 4.], [7., 6.]])
    test = np.array([[300., np.nan]])
    for name in ("first", "second"):
        p, _, model = b.fit_model(b.make_methods()["logit"], x, [0, 0, 1, 1], test, name, tmp_path)
        np.testing.assert_array_equal(model[0][0].statistics_, [4, 4])
        np.testing.assert_allclose(model[0][1].mean_, [4, 4])
        if name == "first":
            original = p
        else:
            np.testing.assert_allclose(original, p, atol=1e-9, rtol=0)


def test_separation_and_labels():
    r = dict(group="a42bda26", split="train", scenario="normal", y=0,
             events=["a"], observation="b", pcap="c", x={b.TEMP+".event_rate": 1})
    b.check([r])
    for change in (dict(split="test"), dict(scenario=b.UNKNOWN), dict(x={"label": 1}),
                   dict(x={b.NET+".scenario_id": 1}), dict(events=[])):
        with pytest.raises(ValueError):
            b.check([{**r, **change}])
    with pytest.raises(ValueError):
        b.check([r, {**r, "group": "782a14f6", "split": "test"}])
    with pytest.raises(ValueError):
        b.columns([r, {**r, "x": {}}])
    with pytest.raises(ValueError):
        b.project({"schema_version": "feature_bundle_v99", "groups": []})


def test_published_primary_results():
    data = b.read(RESULT)
    b.verify(data)
    for mutation in ("metrics", "manifest", "status", "confidence", "input"):
        damaged = deepcopy(data)
        if mutation == "metrics":
            damaged["metrics"]["logit"]["all"]["f1"] = -1
        elif mutation == "manifest":
            damaged["inputs"][0]["split"] = "test"
        elif mutation == "status":
            damaged["candidates"][0]["status"] = "approved"
        elif mutation == "confidence":
            damaged["predictions"]["mad"]["kind"] = "probability"
        else:
            damaged["inputs"][0]["pcap"] = damaged["inputs"][1]["pcap"]
        with pytest.raises(ValueError):
            b.verify(damaged)
