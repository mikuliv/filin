"""Ручные эталоны, границы контракта и отрицательные проверки B8–B12."""
import numpy as np
import pytest

from ml.experiments import campaign_b812 as c, metrics_b812 as m, corpus_b812 as data
from ml.experiments import reliability_b812 as r, study_b812 as study
from ml.experiments.shift_b812 import subset


def test_selective_three_outcomes():
    q=m.metric([0,0,1,1],[.2,.7,.5,.95],[0,1,-1,1])
    assert (q["tn"],q["fp"],q["fn"],q["abstain"])==(1,1,0,1)
    assert q["coverage"]==.75 and q["risk"]==1/3 and q["recall"]==.5
    assert q["recall_accepted"]==1 and q["missed"]==.5
    assert q["brier"]==pytest.approx((.04+.49+.25+.0025)/4)
    q=m.metric([0,1],[.2,.5],[-1,-1])
    assert q["coverage"]==0 and q["risk"] is None and q["tn"]==q["fn"]==0
    q=m.metric([0,0],[.1,.9],[0,1])
    assert q["pr"] is q["recall"] is q["f1"] is None


def test_ranking_ties():
    q=m.curve([0,1,0,1],[.1,.2,.3,.4])
    assert q["aurc"]==pytest.approx((0+.5+1/3+.5)/4)
    assert q["rank_risk"][4]==pytest.approx(1.2/3.2)
    assert m.curve([1,0],[.2,.2])["rank_risk"]==pytest.approx([.5]*8)
    assert m.error_metrics([0,0],[.2,.3])["auroc"] is None
    assert m.cutoffs([1,1],[.1,.3])["safe"] is None


@pytest.mark.parametrize("p",[[],[float("nan")],[float("inf")],[-.1],[1.2]])
def test_invalid(p):
    with pytest.raises(ValueError):
        m.calibration([0]*len(p),p)


def test_separation():
    for k in ("gen","scenario","label","y","source","target"):
        with pytest.raises(ValueError):
            r.matrix([], [k])
    with pytest.raises(ValueError):
        r.base([dict(phase="holdout")])
    with pytest.raises(ValueError):
        r.calibrate({},[dict(phase="training")])
    row=dict(group=2,start="2024-01-01T00:00:00Z",end="2024-01-01T00:00:02Z",
             raw="x",digest="a",phase="training")
    for extra in [dict(raw="x"),dict(group=2),dict(start=row["end"])]:
        other=dict(row,group=3,raw="y",digest="b",phase="validation",
                   start="2024-01-02T00:00:00Z",end="2024-01-02T00:00:02Z")
        other.update(extra)
        with pytest.raises(ValueError):
            data.check([row,other])


def test_conflicting_signal():
    out=r.outcome(True,False,True,True,True,.6,3)
    assert out["deviation"] and out["abstained"] and out["conflict"]
    assert out["hypothesis"]=="UNKNOWN_BEHAVIOR"
    assert out["evidence"]["context"] is None
    assert not r.outcome(False,False,True,True,False,.6,1)["deviation"]


def test_checkpoints(tmp_path,monkeypatch):
    monkeypatch.setattr(c,"ROOT",tmp_path)
    monkeypatch.setattr(data,"ROOT",tmp_path)
    monkeypatch.setattr(c,"resource",lambda _:0)
    with c.exclusive():
        with pytest.raises(FileExistsError):
            c.run(["pilot"])
    (tmp_path/"pause").touch()
    c.run(["pilot"])
    assert not list(tmp_path.glob("pilot-*"))
    (tmp_path/"pause").unlink()
    c.run(["pilot"],1)
    first,second=c.plan("pilot")
    original=c.verify(first,True)
    c.run(["pilot"])
    assert c.verify(first)==original and c.verify(second,True)
    assert len(list(tmp_path.glob("*/attempt*")))==2
    with pytest.raises(ValueError):
        c.verify(dict(first,seed=7))
    with pytest.raises(ValueError):
        data.load(["holdout"])
    path=tmp_path/first["id"]/"data"
    events,obs=c.read_window(path,0,first)
    end=obs["window"]["end"]
    v,q=data.vector(events,end)
    assert q["records"]*4==q["n"]
    assert data.vector(events[::-1],end)[0]==v
    assert data.vector(events+events,end)[1]["duplicates"]==.5
    assert data.vector([],end)[1]["flag"]
    with pytest.raises(ValueError):
        data.vector([dict(events[0],ground_truth=True)],end)
    assert subset([dict(end=end)],[events],"0")[0]["v"]["dns_negative"] is None
    assert subset([dict(end=end)],[events],"clock")[0]["v"]["rate"] is None
    (path/"0.json").write_text("[]")
    with pytest.raises(ValueError):
        c.run(["pilot"])


def test_locked_checks(monkeypatch):
    monkeypatch.setattr(c,"code",lambda:{"invalid":"changed"})
    with pytest.raises(ValueError,match="lock mismatch"):
        study.locked()


def test_oof_group_coverage():
    result=c.b.read(c.DOC/"b812-results.json")
    test=[]
    for fold in result["oof"]["folds"]:
        assert not set(fold["fit"])&set(fold["test"])
        test.extend(fold["test"])
    assert len(test)==len(set(test))==48
    assert result["lock"]==c.b.read(c.LOCK)
    assert set(result["status"].values())<={"REJECTED","INSUFFICIENT_EVIDENCE","REQUIRES_REVISION"}
    assert len(set(result["holdout"]["raw"]))==960
    assert not set(test)&set(result["holdout"]["groups"])


def test_manifest_paths(monkeypatch,tmp_path):
    monkeypatch.setattr(study,"ROOT",tmp_path)
    monkeypatch.setattr(study,"locked",lambda:({},{}))
    with pytest.raises(FileNotFoundError):
        study.evaluate()
    assert not (tmp_path/"opened.json").exists()
