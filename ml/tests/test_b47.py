"""Малые независимые эталоны B4–B7 без локальных данных."""

import pytest

from ml.experiments import evaluate_b47 as ev, campaign_b47 as c, audit_b47 as a
from ml.experiments.behavior_b47 import features, ratio, relative_mad
from ml.experiments.shortcut_b47 import contrasts, sign_test


def event(i, path="/"):
    raw = {"evidence_id":"raw_"+"a"*64, "artifact_type":"log", "sha256":"a"*64,
           "size_bytes":10, "locator":"zeek/http.log"}
    payload = dict(namespace="http.request", method="GET", scheme="http", host="filin.test",
                   path=path, status_code=200, request_bytes=0, response_bytes=1)
    return c.lab._event("http.request", dict(ts=1700000000+i), raw, i, i, payload,
                        "192.0.2.1","192.0.2.2","request","success","200")


END = "2024-01-01T00:00:00Z"


def test_math():
    rows = [event(i, path) for i,path in enumerate(("/","/","/x","/"))]
    x,q = features(rows,END)
    assert x["concentration"] == 10/16
    assert x["resource_share"] == .5 and x["adjacent_repeat"] == 1/3
    assert x["half_overlap"] == .5 and x["gap_median"] == 1000
    assert x["rate"] == 1 and x["per_flow"] is None and q["flag"]
    assert features(rows[::-1],END) == (x,q)
    assert relative_mad([1,2,3,200,300]) == 2/3


def test_empty_short_repeated():
    x,q = features([],END)
    assert all(v is None for v in x.values()) and q["flag"]
    assert ratio(1,0) is None and relative_mad([0,0,2]) is None
    e = event(0)
    x,q = features([e,e],END)
    assert x["gap_median"] is x["rate"] is x["adjacent_repeat"] is None
    assert q["duplicates"] == .5 and q["n"] == 1


def test_forbidden():
    with pytest.raises(ValueError,match="future"):
        features([event(0)],"2000-01-01T00:00:00Z")
    with pytest.raises(ValueError,match="leakage"):
        features([dict(event(1),label=0)],END)
    with pytest.raises(ValueError):
        ev.fit([{"split":"holdout"}])


@pytest.mark.parametrize("bad",[float("nan"),float("inf"),-float("inf")])
def test_bad(bad):
    with pytest.raises(ValueError):
        ratio(bad,1)
    with pytest.raises(ValueError):
        ev.metrics([1],[bad],[0])


def test_metrics():
    out = ev.metrics([0,1,1,0],[.1,.7,.2,.3],[0,1,0,0])
    assert out["f1"] == pytest.approx((2/3+4/5)/2)
    assert out["brier"] == pytest.approx((.01+.09+.64+.09)/4)
    assert out["risk"] == .25 and out["recall"] == .5
    out = ev.metrics([0,1],[.1,.7],[-1,-1],False)
    assert out["risk"] is out["f1"] is out["accepted_f1"] is None
    assert out["tn"] == out["coverage"] == 0 and out["abstain"] == 2
    one = ev.metrics([0,0],[.1,.9],[0,1])
    assert one["f1"] is one["recall"] is one["brier"] is None
    assert one["fpr"] == .5


def test_grouped():
    assert sign_test([1]*4)["p"] == 2/16
    rows = [dict(group=r["id"],cell=cell) for r in c.plan("training") for cell in r["cells"]]
    result = contrasts(rows,[r["cell"][1]==12 for r in rows])
    assert result["length"]["mean"] == 1 and result["length"]["flips"] == 32
    assert result["reuse"]["mean"] == 0
    assert len({r["id"] for p in c.PHASES for r in c.plan(p)}) == 25
    assert list(c.plan("training")) == list(c.plan("training"))


@pytest.mark.parametrize("field",["pcap","bundle","session","target","group"])
def test_disjoint(field):
    rows = [dict(pcap=i,bundle=i,session=i,target=i,group=i,split=i,generator="g",config=0,events=[],start=str(i),end=str(i),x={})
            for i in range(2)]
    assert not a.check(rows)["overlaps"]
    rows[1][field] = 0
    with pytest.raises(ValueError):
        a.check(rows)


def test_resume(tmp_path,monkeypatch):
    monkeypatch.setattr(c,"ROOT",tmp_path)
    calls = []
    def execute(item,deadline):
        calls.append(item["id"])
        folder = tmp_path/item["id"]
        folder.mkdir(exist_ok=True)
        if len(calls)==2:
            raise KeyboardInterrupt
        (folder/"ok").mkdir()
        c.b.save(folder/"complete.json",dict(attempt="ok",plan=item,protocol=c.b.sha(c.PROTOCOL),files={}))
    monkeypatch.setattr(c,"execute",execute)
    monkeypatch.setattr(c,"limits",lambda *args:None)
    with pytest.raises(KeyboardInterrupt):
        c.run(["validation"],120,2)
    c.run(["validation"],120,2)
    assert calls == ["validation-00","validation-01","validation-01"]
    (tmp_path/"validation-00/ok/broken").touch()
    with pytest.raises(ValueError,match="damaged"):
        c.run(["validation"],120,2)


def test_budget():
    for args in [(21600,0,10**11,10**10),(0,15*10**9,10**11,10**10),
                 (0,0,2*10**10,10**10),(0,0,10**11,10**9)]:
        with pytest.raises(RuntimeError):
            c.limits(*args)
