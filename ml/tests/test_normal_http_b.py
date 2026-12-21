"""Парные эффекты проверяются без доступа к Docker или бинарным моделям."""
from copy import deepcopy

import pytest

from ml.experiments import normal_http_b as exp


@pytest.fixture
def groups():
    groups = []
    for i in range(3):
        rows = []
        for j, cell in enumerate(exp.schedule(i)):
            _, delay, reuse = cell
            rows.append(dict(cell=list(cell), pcap=f"{i}-{j}", bundle=f"bundle-{i}-{j}",
                             http=8, flows=1 if reuse else 8, intervals=[delay]*7,
                             estimates={"logit": .9 if reuse else .1,
                                        "forest": .6, "short": .1 if delay == 120 else .9},
                             native=[.6, -1, ["low_hypothesis_margin"]]))
        groups.append(dict(rows=rows, target=str(i)))
    return groups


def test_paired_contrasts(groups):
    report = exp.summarize(groups)
    assert report["logit"]["pairs"]["reuse_minus_fresh"] == dict(
        effects=[1., 1., 1.], flips=18, signal=True)
    assert report["logit"]["pairs"]["slow_minus_fast"]["flips"] == 0
    assert report["short"]["pairs"]["slow_minus_fast"]["effects"] == [-1., -1., -1.]
    assert report["filin"]["accepted"] == report["forest"]["accepted"] == 0
    assert report["forest"]["alarms"] == 36
    assert report["logit"]["selective_errors"] == 18


def test_changed_direction(groups):
    for row in groups[1]["rows"]:
        row["estimates"]["logit"] = 1-row["estimates"]["logit"]
    pair = exp.summarize(groups)["logit"]["pairs"]["reuse_minus_fresh"]
    assert pair["flips"] == 18 and not pair["signal"]


def test_incomplete_or_repeated(groups):
    for field in ("pcap", "bundle"):
        damaged = deepcopy(groups)
        damaged[0]["rows"][1][field] = damaged[0]["rows"][0][field]
        with pytest.raises(ValueError):
            exp.summarize(damaged)
    groups[0]["rows"].pop()
    with pytest.raises(ValueError):
        exp.summarize(groups)


def test_wrong_transport_or_score(groups):
    record = groups[0]["rows"][0]
    record["flows"] = 2
    with pytest.raises(ValueError):
        exp.summarize(groups)
    record["flows"] = 1 if record["cell"][2] else 8
    record["estimates"]["logit"] = float("nan")
    with pytest.raises(ValueError):
        exp.summarize(groups)


def test_damaged_model_is_never_loaded(tmp_path, monkeypatch):
    monkeypatch.setattr(exp.b, "OUT", tmp_path)
    (tmp_path / "logit.joblib").write_bytes(b"damaged")
    monkeypatch.setattr(exp.joblib, "load", lambda _: pytest.fail("unverified bytes"))
    with pytest.raises(ValueError, match="unexpected B1"):
        exp.load_models()


def test_reused_target_and_negative_interval(groups):
    damaged = deepcopy(groups)
    damaged[1]["target"] = damaged[0]["target"]
    with pytest.raises(ValueError):
        exp.summarize(damaged)
    groups[0]["rows"][0]["intervals"][0] = -1
    with pytest.raises(ValueError):
        exp.summarize(groups)


def test_published_summary():
    path = exp.Path(__file__).resolve().parents[2] / exp.REPORT
    result = exp.b.read(path)
    assert result["models"] == exp.MODELS
    assert exp.summarize(result["groups"]) == result["summary"]


def test_length_pairs(groups):
    for i, group in enumerate(groups):
        for row, cell in zip(group["rows"], exp.schedule(i, length=True)):
            _, count, reuse = cell
            paths, delay, _ = exp.requests(cell)
            assert len(paths) == count and delay == 20
            row.update(cell=list(cell), http=count, flows=1 if reuse else count,
                       intervals=[delay] * (count - 1))
            row["estimates"]["logit"] = .9 if count == 8 else .1
    summary = exp.summarize(groups, length=True)["logit"]
    assert summary["pairs"]["eight_minus_four"] == dict(
        effects=[1., 1., 1.], flips=18, signal=True)
    assert summary["pairs"]["reuse_minus_fresh"]["flips"] == 0
    with pytest.raises(ValueError):
        exp.summarize(groups)


def test_published_length_and_disjoint_captures():
    path = exp.Path(__file__).resolve().parents[2] / exp.REPORT
    first = exp.b.read(path)
    second = exp.b.read(path.with_name("detection-b-length.json"))
    assert second["models"] == exp.MODELS
    assert exp.summarize(second["groups"], length=True) == second["summary"]
    groups = first["groups"] + second["groups"]
    assert len({g["target"] for g in groups}) == 6
    for field in ("pcap", "bundle"):
        assert len({r[field] for g in groups for r in g["rows"]}) == 72
