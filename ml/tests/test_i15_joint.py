import pytest
from ml.experiments.i15.metrics import candidates, pairs, rates, exposure
from ml.experiments.i15.audit import unique, public


def test_matching():
    assert candidates(["a", "a", "b"], ["a", "a"]) == [{0, 1}, {0, 1}, set()]
    assert candidates([1, 1], [1, 1], True) == [{0}, {1}]
    assert candidates([1, 2], [2, 1], True) == [{1}, {0}]


def test_split_merge():
    x = pairs(dict(enumerate("aabb")), dict(enumerate("xxxy")))
    assert (x["tp"], x["fp"], x["fn"]) == (1, 2, 1)
    assert x["mixed"] == x["split"] == 1 and x["f1"] == 0.4
    assert pairs({1: "a", 2: "a"}, {1: None, 2: None})["precision"] is None


def test_overlap():
    assert exposure([["a", "a", "b"], ["a"]]) == {"a": 2, "b": 1}
    x = rates(["abstain"], 1)
    assert x["conditionalFPR"] is None and x["coverage"] == 0
    x = rates(["abstain", "positive", "negative"], 0.5)
    assert (
        x["conditionalFPR"] == 0.5
        and x["positiveRate"] == 1 / 3
        and x["perHour"] == 2
        and x["attackRecall"] is None
    )
    with pytest.raises(ValueError):
        rates([], 0)


def test_guards():
    with pytest.raises(ValueError):
        unique(["a", "a"])
    with pytest.raises(ValueError):
        public([{"x": {"task": 1}}])


from ml.experiments.i15.audit import digest, verify, encode
from ml.experiments.i15.reference import reference
from ml.experiments.i15.study import category, metrics


def test_missing_corrupt(tmp_path):
    p = tmp_path / "manifest"
    with pytest.raises(FileNotFoundError):
        reference("check03", {}, tmp_path)
    p.write_bytes(b"{}")
    (tmp_path / "seal").write_bytes(b"bad")
    with pytest.raises(ValueError, match="seal"):
        reference("check03", {}, tmp_path)
    p.write_bytes(
        encode(dict(format="leaf-pilot/2", category="reference", run="other"))
    )
    (tmp_path / "seal").write_text(digest(p.read_bytes()))
    with pytest.raises(ValueError, match="identity"):
        reference("check03", {}, tmp_path)


def test_locked(tmp_path):
    p = tmp_path / "decisions.jsonl"
    p.write_bytes(b"abc")
    assert (
        digest(p.read_bytes())
        == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    index = tmp_path / "integrity.json"
    index.write_bytes(encode({p.name: digest(p.read_bytes())}))
    root = digest(index.read_bytes())
    assert verify(tmp_path, root)
    p.write_bytes(b"changed")
    with pytest.raises(ValueError):
        verify(tmp_path, root)
    p.unlink()
    with pytest.raises(ValueError):
        verify(tmp_path, root)


def test_grouped():
    x = dict(
        state="pure",
        run="a",
        client="c",
        actions=[1, 1, 2],
        units=[3],
        certainUnits=[],
        possibleUnits=[3, 4],
        apps=["files"],
        methods={"test": "positive"},
        allOutside=False,
        withoutRank=True,
    )
    a = metrics([x, x], 1, 4, 1, "test")
    assert (
        a["affectedTasks"] == 1
        and a["affectedActions"] == 2
        and a["taskBoundsWithoutOrder"] == [0, 2]
    )
    assert a["actionMultiplicity"] == {2: 2} and a["joint"] == {2: 2}
    assert category(dict(state="wrong"), "negative") == 3
    assert category(dict(state="wrong"), "positive") == 4
    assert category(dict(state="missing"), "abstain") == 7
    assert category(dict(state="ambiguous"), "positive") == 6


def test_clock_domains():
    from ml.experiments.i15.reference import check_interval

    check_interval(1, 2, 1, 3)
    for args in [(1, 2, 1.5, 3), (2, 1, 0, 3), (1, 4, 0, 3)]:
        with pytest.raises(ValueError):
            check_interval(*args)
