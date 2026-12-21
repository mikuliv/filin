"""Границы импорта, проверка измерений и повторный расчёт."""

import io, json, hashlib
import dpkt, numpy as np, pytest
from ml.experiments.b1317 import ingest as imp
from ml.experiments.b1317.audit import metrics, curve, read, sha, OUT, ROOT, overlaps
from ml.experiments.b1317.study import delta, adjusted, sample, collect
from ml.experiments.b1317.observations import DATA, CACHE, build, vector
from lab.research.b1317.runner import verify, joins

ROW = dict(zip(imp.ZE, [1700000000, "abc", "192.0.2.1", 43210, "192.0.2.2", 80, "tcp"]))


def encode(obj):
    return json.dumps(obj).encode()


def test_zeek():
    tsv = (
        "#fields\t" + "\t".join(ROW) + "\n" + "\t".join(map(str, ROW.values()))
    ).encode()
    assert list(imp.parse(tsv, "zeek-tsv")) == list(imp.parse(encode(ROW), "zeek-json"))


@pytest.mark.parametrize(
    "k,v",
    [
        ("ts", float("nan")),
        ("ts", float("inf")),
        ("ts", 1),
        ("proto", "bogus"),
        ("id.orig_h", "300.0.0.1"),
        ("id.orig_p", -1),
        ("id.resp_p", 1.3),
        ("ground_truth", "x"),
    ],
)
def test_bad_row(k, v):
    with pytest.raises(ValueError):
        list(imp.parse(encode({**ROW, k: v}), "zeek-json"))


@pytest.mark.parametrize("name", ["../x", "..", "D:evil", "/tmp/x", "foo:bar", "test."])
def test_escape(name):
    with pytest.raises(ValueError):
        imp.safe(imp.BASE, name)


@pytest.mark.parametrize(
    "raw,fmt",
    [
        (b"\xff", "jsonl"),
        (b"PK\x03\x04", "ctu"),
        (b"{}", "zeek-json"),
        (b"[]", "jsonl"),
        (b"StartTime,Label\n1,0", "ctu"),
    ],
)
def test_malformed(raw, fmt):
    with pytest.raises(ValueError):
        list(imp.parse(raw, fmt))


def test_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(imp, "ROOT", tmp_path)
    monkeypatch.setattr(imp, "BASE", tmp_path / "inbox")
    imp.BASE.mkdir()
    p = imp.BASE / "input"
    p.write_bytes(encode(ROW))
    m = dict(
        id="t",
        file="input",
        sha256=sha(p),
        format="zeek-json",
        version="v1",
        origin="fixture",
        license="test",
        units="epoch_s",
        trust="test",
        labels="none",
        limitations="test",
    )
    assert imp.process(m)["quality"]["usable"] == 1
    for change in (dict(units="ms"), dict(sha256="0" * 64)):
        with pytest.raises(ValueError):
            imp.process({**m, **change})
    p.write_bytes(encode(ROW) + b"\n" + encode(ROW))
    with pytest.raises(ValueError, match="duplicate"):
        imp.process({**m, "sha256": sha(p)})


def test_capture_formats():
    f = io.BytesIO()
    writer = dpkt.pcap.Writer(f)
    writer.writepkt(bytes(64), ts=1700000000)
    raw = f.getvalue()
    with pytest.raises(ValueError):
        list(imp.parse(raw[:-1], "pcap"))
    other = io.BytesIO()
    dpkt.pcapng.Writer(other).writepkt(bytes(64), ts=1700000000)
    assert list(imp.parse(raw, "pcap")) == list(imp.parse(other.getvalue(), "pcapng"))


def test_metrics():
    x = metrics([1, 0, 1, 0], [0.8, 0.7, 0.2, 0.1], [1, 1, 0, 0])
    assert x["f1"] == x["weighted"] == x["risk"] == 0.5
    assert x["roc"] == 0.75 and x["ap"] == pytest.approx(5 / 6)
    assert x["brier"] == pytest.approx(0.295)
    assert curve([1, 0], [0.5, 0.5]) == dict(aurc=0.5, risk80=0.5)
    assert metrics([1, 0], [0, 0], [-1, -1])["risk"] is None
    assert metrics([0], [0.2], [0])["recall"] is None
    with pytest.raises(ValueError):
        metrics([-1], [0.5], [1])
    with pytest.raises(ValueError):
        metrics([1], [np.nan], [0])


def test_group_dependence():
    assert (
        overlaps([dict(split="train", id="x"), dict(split="test", id="x")], "id") == 1
    )
    with pytest.raises(ValueError):
        next(sample(np.array([1, 1])))
    g = np.repeat(np.arange(6), 3)
    ix = next(sample(g))
    assert np.all(np.diff(ix.reshape(-1, 3), axis=1) == 1)
    assert delta(np.array([1, 0]), np.array([True, False])) == 1
    assert (
        adjusted(np.array([1, 0]), np.array([True, False]), np.array([1, 2]))["delta"]
        is None
    )


@pytest.mark.skipif(not (CACHE / "run000.json").exists(), reason="local pilot")
def test_pilot():
    folder = DATA / "run000"
    assert verify(folder)["id"] == "run000"
    assert len(list(joins(folder))) == 20
    build(0, True)
    x = read(CACHE / "run000.json")[0]
    assert x["v"]["auth_failure"] is None
    with pytest.raises(ValueError, match="future"):
        vector(x["events"], "2000-01-01T00:00:00Z")
    for fmt in ["json", "jsonl"]:
        assert list(imp.parse(encode(x["events"][0]), fmt)) == x["events"][:1]
    raw = folder / "raw"
    for path, fmt in [("traffic.pcap", "pcap"), ("conn.log", "zeek-json")]:
        assert len(list(imp.parse((raw / path).read_bytes(), fmt))) > 20


@pytest.mark.skipif(
    not (ROOT / "predictions.json").exists(), reason="local predictions"
)
def test_primary():
    res = read(OUT / "results.json")
    assert sha(ROOT / "predictions.json") == res["predictions"]
    data = read(ROOT / "predictions.json")[960:]
    assert len(set(x["id"] for x in data)) == len(data)
    for k, m in res["lab"]["metrics"].items():
        p, d = zip(*(x["pred"][k] for x in data))
        assert m["fp"] == sum(v == 1 for v in d)
        assert m["abstain"] == d.count(-1)
        assert m["risk"] == metrics([0] * len(d), p, d, False)["risk"]
    assert res["lab"]["G8"]["conflicts"] == sum(
        x["pred"]["D2"][1] != x["pred"]["D3"][1] for x in data
    )


def test_resume(tmp_path, monkeypatch):
    from lab.research.b1317 import runner

    monkeypatch.setattr(runner, "DATA", tmp_path / "captures")
    monkeypatch.setattr(runner, "PAUSE", tmp_path / "pause")
    runner.main("pause")
    assert runner.PAUSE.exists()
    monkeypatch.setattr(runner, "docker", lambda *a: "foreign" if a[0] == "ps" else "")
    with pytest.raises(ValueError, match="project exists"):
        runner.main("resume")
    assert not runner.PAUSE.exists()
    folder = runner.DATA / "run000"
    folder.mkdir()
    (folder / "receipt.json").write_text("{}")
    with pytest.raises(ValueError, match="unsafe"):
        runner.capture(0, {})
    assert (folder / "receipt.json").read_text() == "{}"


def test_ctu_unknown():
    row = "2011/08/16 13:51:24.049047,1,tcp,192.0.2.2,4000,->,192.0.2.1,80,CON,0,0,2,100,50,flow=Other"
    with pytest.raises(ValueError, match="category"):
        list(imp.parse((",".join(imp.FIELDS) + "\n" + row).encode(), "ctu"))


def test_tables():
    if not (OUT / "results.json").exists():
        pytest.skip("before analysis")
    from ml.experiments.b1317.report import render, svg
    import xml.etree.ElementTree as ET

    r = read(OUT / "results.json")
    assert render(r) == (OUT / "tables.md").read_text(encoding="utf8")
    assert svg(r) == (OUT / "comparison.svg").read_text(encoding="utf8")
    ET.fromstring(svg(r))
