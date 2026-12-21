import json
from itertools import islice
from pathlib import Path
import pytest
from ml.experiments.b2832 import leaf, study, evaluate, windows


@pytest.fixture
def sample():
    if not (leaf.ROOT / "events/vsourcecheck03/manifest").exists():
        pytest.skip("L15")
    return leaf.load("check03")


def test_import_and_channels(sample):
    m, l = sample
    assert m["normalRows"] == sum(map(len, l.values())) + 2
    assert m["matched"] == len(l["app0"]) + len(l["app1"])
    assert m["channels"]["0"]["queries"] is None
    assert m["contextHits"] == m["matched"]
    for i in "01":
        h = l["http" + i]
        groups = list(
            windows.windows(
                l, i, leaf.datetime.fromisoformat(m["source"]["start"]).timestamp(), []
            )
        )
        for kind in ("uid", "fixed", "session_http"):
            assert sorted(
                x["offset"] for k, _, _, s in groups if kind == k for x in s
            ) == sorted(x["offset"] for x in h)


@pytest.mark.parametrize(
    "bad",
    [
        "../office01",
        "reference",
        "vreferenceoffice01",
        "check03/..",
        "../archives",
        "check03",
    ],
)
def test_scope_before_io(monkeypatch, bad):
    def denied(*a):
        pytest.fail("filesystem")

    monkeypatch.setattr(Path, "resolve", denied)
    with pytest.raises(ValueError, match="scope"):
        leaf.package(Path("."), bad, "reference" if bad == "check03" else "source")


def test_link_escape(tmp_path):
    folder = tmp_path / "events/vnormalcheck03"
    folder.mkdir(parents=True)
    other = tmp_path / "other"
    other.write_bytes(b"{}")
    (folder / "manifest").hardlink_to(other)
    with pytest.raises(ValueError, match="path"):
        leaf.package(tmp_path, "check03", "normal")


@pytest.mark.parametrize("fault", ["run", "format", "hash", "seal", "name", "missing"])
def test_envelope(tmp_path, monkeypatch, fault):
    p = tmp_path / "events/vnormalcheck03"
    p.mkdir(parents=True)
    m = dict(
        category="normal",
        format="leaf-pilot/2",
        run="check03",
        hashes={"events": leaf.digest(b"[]")},
    )
    if fault == "run":
        m["run"] = "pair42"
    if fault == "format":
        m["format"] = "leaf-pilot/3"
    if fault == "name":
        m["hashes"] = {"../reference": "0"}
    raw = json.dumps(m).encode()
    (p / "manifest").write_bytes(raw)
    (p / "seal").write_text("0" if fault == "seal" else leaf.digest(raw))
    monkeypatch.setitem(leaf.PLAN["runs"]["check03"], "normal", leaf.digest(raw))
    if fault != "missing":
        (p / "events").write_bytes(b"1" if fault == "hash" else b"[]")
    with pytest.raises(FileNotFoundError if fault == "missing" else ValueError):
        leaf.package(tmp_path, "check03", "normal")


def test_projection():
    raw = {"app0": b'{"ts":1,"status":200}\n'}
    row = dict(
        source="app0",
        sha256=leaf.digest(raw["app0"]),
        record_offset=0,
        source_record_id=leaf.digest(raw["app0"]),
        domain="server",
        order="UNKNOWN",
        chain=["jsonl/1", "projection/1"],
        payload={"status": 200},
        event_time="1970-01-01T00:00:01+00:00",
    )
    assert leaf.check_rows(raw, [row], 0, 2)["app0"][0]["status"] == 200
    for wrong in [
        [row, row],
        [row | dict(record_offset=1)],
        [row | dict(payload={})],
        [],
    ]:
        with pytest.raises(ValueError):
            leaf.check_rows(raw, wrong, 0, 2)
    with pytest.raises(ValueError):
        leaf.check_rows(raw, [row], 2, 3)
    with pytest.raises(json.JSONDecodeError):
        leaf.check_rows({"app0": b"{"}, [], 0, 2)


def test_real_features_and_repeat(sample):
    m, l = sample

    def first():
        return next(windows.observations("check03", m, l, []))

    x = first()
    h = [
        z
        for z in l["http0"]
        if z["uid"] == min(l["http0"], key=lambda z: z["ts"])["uid"]
    ]
    assert x["v"]["error_share"] == sum(z["status_code"] >= 400 for z in h) / len(h)
    assert x["v"]["per_flow"] == len(h)
    assert x["v"]["resource_share"] == len({z["uri"] for z in h}) / len(h)
    assert x["v"]["dns_negative"] is None and x["v"]["account_share"] is None
    assert x["v"]["rate"] == pytest.approx(
        (len(h) - 1) / (max(z["ts"] for z in h) - min(z["ts"] for z in h)), rel=1e-5
    )
    before = {p: study.sha(evaluate.OLD / p) for p in leaf.PLAN["models"]}
    result = evaluate.evaluate([x], {"check03": m})
    assert study.encode(result) == study.encode(
        evaluate.evaluate([first()], {"check03": m})
    )
    assert before == {p: study.sha(evaluate.OLD / p) for p in before}


def test_schema(monkeypatch):
    monkeypatch.setattr(evaluate, "models", lambda: (None, None, None))
    for names in (leaf.PLAN["features"][::-1], leaf.PLAN["features"][:-1]):
        with pytest.raises(ValueError, match="order"):
            evaluate.evaluate([dict(v=dict.fromkeys(names))], {})


def test_incompatible(monkeypatch):
    m = evaluate.frozen()
    m["D2"][0][0].strategy = "mean"
    monkeypatch.setattr(evaluate, "frozen", lambda: m)
    with pytest.raises(ValueError, match="preprocessing"):
        evaluate.models()


def test_denominators():
    skip = evaluate.decision(0.8, -1, ["conflict"])
    assert study.metrics([skip], 60)["coverage"] == 0
    x = study.metrics(
        [skip, evaluate.decision(0.7, 1), evaluate.decision(0.1, 0)], 1800
    )
    assert x["coverage"] == 2 / 3 and x["positiveRate"] == 1 / 3 and x["perHour"] == 2
    with pytest.raises(ValueError):
        study.metrics([skip], 0)
    with pytest.raises(ValueError):
        evaluate.decision(float("nan"), 1)


def test_integrity(tmp_path):
    p = tmp_path / "decisions.jsonl"
    p.write_bytes(b"{}")
    index = tmp_path / "integrity.json"
    index.write_bytes(study.encode({p.name: study.sha(p)}))
    root = study.sha(index)
    assert study.verify(tmp_path, root)
    p.write_bytes(b"")
    with pytest.raises(ValueError, match="member"):
        study.verify(tmp_path, root)
    p.unlink()
    with pytest.raises(ValueError, match="members"):
        study.verify(tmp_path, root)


def test_b17():
    from ml.experiments.b2327.inputs import inputs, ROOT, read
    from ml.experiments.b1317.observations import vector

    data = list(islice(inputs("lab"), 5))
    prev = {x["id"]: x for x in read(ROOT / "predictions.json")}
    for x in data:
        assert vector(x["events"], x["trace"]["time"]["end"])[0] == x["v"]
    pred, _ = evaluate.predict(evaluate.frozen(), data)
    for i, x in enumerate(data):
        for k in ("D2", "D3", "D4", "D5"):
            assert [v[i] for v in pred[k]] == pytest.approx(prev[x["id"]]["pred"][k])
