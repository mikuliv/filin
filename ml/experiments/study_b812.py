"""Предварительная фиксация, однократное открытие и детерминированная сверка."""
import json
import pickle
import sys
import time
from collections import Counter

import numpy as np
import psutil
from threadpoolctl import threadpool_limits

from ml.experiments import campaign_b812 as c, reliability_b812 as r, shift_b812 as s
from ml.experiments import metrics_b812 as m, corpus_b812 as data
from ml.experiments.campaign_b812 import b, ROOT, DOC, LOCK


def artifacts():
    return {p.parent.name:b.sha(p) for p in ROOT.glob("*/complete.json") if not p.parent.name.startswith("holdout")}


def timing(models,rows):
    result = {}
    for key in ("D2","D3","D4","meta"):
        elapsed = []
        for row in rows[:60]:
            start = time.perf_counter_ns()
            if key=="meta":
                r.ranking(models,[row])
            else:
                models[key].predict_proba(r.matrix([row],r.COMPACT if key=="D4" else r.NAMES))
            elapsed.append(time.perf_counter_ns()-start)
        result[key] = dict(b.describe_time(elapsed),bytes=len(pickle.dumps(models[key])))
    return result


def freeze():
    if LOCK.exists() or any(ROOT.glob("holdout-*")):
        raise ValueError("already frozen")
    rows = data.load(c.PHASES[:-1])
    train,val,cal,test = [[v for v in rows if v["phase"]==k] for k in c.PHASES[2:-1]]
    models,audit = r.fit(train)
    cuts = r.calibrate(models,cal)
    val_result = r.evaluate(models,val,cuts)
    fit2,audit2 = r.fit(train)
    if audit!=audit2 or r.calibrate(fit2,cal)!=cuts or not b.compare(val_result,r.evaluate(fit2,val,cuts)):
        raise ValueError("training replay")
    b.joblib.dump(models,ROOT/"models.joblib")
    b.save(ROOT/"oof.json",audit)
    origin = s.origin(train)
    shift = s.shift(train,test)
    transfer = s.transfer(train)
    prior = data.docker_test()
    docker = data.historical_test(prior)
    for k in ("D2","D3","D4"):
        v = models[k].predict_proba(r.matrix(prior,r.COMPACT if k=="D4" else r.NAMES))[:,1]
        docker[k] = dict(fp=int(sum(v>=.5)),n=len(v),scores=v.tolist())
    trial = dict(validation=val_result,internal=r.evaluate(models,test,cuts),transfer=transfer,
                 docker=docker,origin=origin,shift=shift,timing=timing(models,test),
                 memory=psutil.Process().memory_info().rss)
    b.save(ROOT/"trial.json",trial)
    b.save(LOCK,dict(schema_version="b812_lock_v1",design=b.canonical_digest([c.SPEC,c.AMEND]),
                     code=c.code(),groups=artifacts(),history=b.sha(ROOT/"reconstructed.joblib"),
                     checks={n:b.sha(ROOT/n) for n in ("models.joblib","trial.json","oof.json","diagnostic.json")},
                     features=list(r.NAMES),compact=list(r.COMPACT),policies=r.POLICY,
                     params={k:models[k][-1].get_params() for k in ("D2","D3","D4","D6","meta","R12","R13")},
                     cuts=cuts,ids=list(val_result["metrics"]),versions=[b.sklearn.__version__,np.__version__]))
    print(audit["errors"],val_result["metrics"]["D3"]["f1"])


def locked():
    lock = b.read(LOCK)
    if (lock["code"]!=c.code() or lock["design"]!=b.canonical_digest([c.SPEC,c.AMEND])
            or lock["groups"]!=artifacts() or any(b.sha(ROOT/k)!=v for k,v in lock["checks"].items())):
        raise ValueError("lock mismatch")
    if json.loads(c.c.subprocess.check_output(["git","show","HEAD:docs/research/b812-lock.json"]))!=lock:
        raise ValueError("commit required")
    return b.joblib.load(ROOT/"models.joblib"),lock["cuts"]


def stress():
    models,cuts = locked()
    b.save(ROOT/"degradation.json",s.degradation(models,data.load(["internal"]),cuts))


def evaluate(repeat=False):
    models,cuts = locked()
    seal = ROOT/"opened.json"
    manifest = dict(lock=b.sha(LOCK),test=[b.sha(ROOT/item["id"]/"complete.json") for item in c.plan("holdout")])
    if repeat:
        if b.read(seal)!=manifest:
            raise ValueError("snapshot changed")
    else:
        with seal.open("x",encoding="utf8") as handle:
            json.dump(manifest,handle)
    development = data.load(c.PHASES[:-1])
    rows = data.load(["holdout"])
    data.check(development+rows)
    info = r.evaluate(models,rows,cuts)
    predictions = {k:np.asarray(v[1]) for k,v in info["predictions"].items()}
    diagnostic = b.read(ROOT/"diagnostic.json")["C5-R"]
    diag = [[v["y"] for v in development if v["phase"]=="diagnostic"],diagnostic["decisions"]]
    info["intervals"] = m.bootstrap(info["y"],info["groups"],predictions,info["scores"],diag,None)
    info["shift"] = s.shift([v for v in development if v["phase"]=="training"],rows)
    info["native_reasons"] = dict(Counter(x for v in rows for x in v["signals"]["reasons"]))
    info["grouped"] = {}
    for name in ("env","gen"):
        parts = {}
        for k in sorted(set(info[name])):
            ix = np.array(info[name])==k
            y = np.array(info["y"])[ix]
            parts[str(k)] = {method:m.metric(y,np.array(p)[ix],np.array(d)[ix],method not in ("D0","D1","D5"))
                             for method,(p,d) in info["predictions"].items()}
            err = (predictions["D3"][ix]!=y).astype(int)
            parts[str(k)]["rank"] = {key:m.error_metrics(err,np.array(info["scores"][key])[ix])
                                      for key in ("R1","meta")}
        info["grouped"][name] = parts
    path = ROOT/"final.json"
    if repeat and path.exists():
        if not b.compare(info,b.read(path)):
            raise ValueError("replay mismatch")
        print("replay OK")
    else:
        b.save(path,info)
        print(info["intervals"])


if __name__=="__main__":
    with threadpool_limits(limits=1):
        {"freeze":freeze,"open":evaluate,"replay":lambda:evaluate(True),"stress":stress}[sys.argv[1]]()
