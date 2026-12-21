"""Нормализация симуляции. Метки и факторы опыта хранятся отдельно от входов."""
import sys
import time
from collections import Counter

import numpy as np
from ml.experiments import campaign_b812 as c, evaluate_b47 as old
from ml.experiments.campaign_b812 import b, lab, ROOT, DOC
from ml.experiments.behavior_b47 import features, FIELDS, COMPACT, BLOCKS

NAMES = FIELDS+("dns_negative","auth_failure")
MASKS = ("0","01","02","03","012","013","0123")


def vector(events,end):
    values,q = features(events,end)
    for k,kind in [("dns_negative","dns.query"),("auth_failure","auth.attempt")]:
        records = {e["provenance"]["source_record_id"]:e for e in events if e["event_type"]==kind}
        values[k] = (sum(e["action"]["outcome"]=="failure" for e in records.values())/len(records)
                     if records else None)
    q["records"] = len({e["provenance"]["source_record_id"].rsplit(":",1)[0] for e in events})
    return values,q


def extract(item,i):
    events,obs = c.read_window(ROOT/item["id"]/"data",i,item)
    end = obs["window"]["end"]
    v,q = vector(events,end)
    bundle = lab.build_feature_bundle(obs,events,interaction_graph=lab.build_interaction_graph([obs],[events]))
    det,_ = lab.detect(bundle)
    native = b.native(bundle,[d.detector_id for d in b.DETECTORS])
    return dict(v=v,q=q,x=b.project(bundle),native=native,signals=det["abstention"],
                outputs=[[r["decision"],r["score"]] for r in det["detector_outputs"]],
                hypotheses=[[r["taxonomy_node_id"],r["support_score"]] for r in det["hypotheses"][:3]],
                digest=obs["canonical_digest"],start=obs["window"]["start"],end=end)


def load(phases):
    """Чтение только указанных фаз. Ровно одна строка на исходное окно."""
    result = []
    for phase in phases:
        if phase=="holdout" and not (ROOT/"opened.json").exists():
            raise ValueError("sealed")
        for item in c.plan(phase):
            folder = ROOT/item["id"]
            meta = c.verify(item)
            path = folder/"vectors.json"
            key = b.canonical_digest([meta["files"],c.code()["corpus_b812.py"]])
            if not path.exists():
                t = time.perf_counter()
                rows = [extract(item,i) for i in range(c.SPEC["size"])]
                b.save(path,dict(key=key,rows=rows,digest=b.canonical_digest(rows),seconds=time.perf_counter()-t))
            data = b.read(path)
            if data["key"]!=key or b.canonical_digest(data["rows"])!=data["digest"]:
                raise ValueError("feature checksum")
            truth = b.read(folder/"data/truth.json")
            for i,(r,y) in enumerate(zip(data["rows"],truth,strict=True)):
                result.append(dict(r,group=item["index"],slot=i,gen=item["gen"],env=item["env"],
                                   family=item["family"],y=y,phase=phase,raw=meta["files"][f"{i}.json"]))
    check(result)
    return result


def check(rows):
    if not rows:
        raise ValueError("empty")
    for field in ("raw","digest"):
        if len(set(r[field] for r in rows))!=len(rows):
            raise ValueError("duplicate "+field)
    owners = {}
    last = None
    for r in sorted(rows,key=lambda a:lab.parse_time(a["start"])):
        if owners.setdefault(r["group"],r["phase"])!=r["phase"]:
            raise ValueError("group overlap")
        if last and lab.parse_time(r["start"])<=last:
            raise ValueError("time overlap")
        last = lab.parse_time(r["end"])
    return len(owners)


def historical():
    """Однократная реконструкция. Сравнение отпечатков всех параметров до использования."""
    path = ROOT/"reconstructed.joblib"
    tag = ROOT/"reconstructed.json"
    if not tag.exists():
        if (ROOT/"opened.json").exists() or path.exists():
            raise ValueError("missing receipt")
        models,_ = old.locked()
        b.joblib.dump(models,path)
        b.save(tag,dict(sha=b.sha(path),fingerprints=old.fingerprints(models)))
    receipt = b.read(tag)
    if receipt["sha"]!=b.sha(path) or receipt["fingerprints"]!=b.read(old.c.LOCK)["models"]:
        raise ValueError("historical mismatch")
    if c.LOCK.exists() and b.read(c.LOCK)["history"]!=receipt["sha"]:
        raise ValueError("historical snapshot")
    return b.joblib.load(path)


def historical_test(rows):
    models = historical()
    return {k+"-R":old.summarize(rows,*old.predict(models,rows,k),True) for k in ("C5","C6","C9")}


def docker_test():
    rows = []
    for folder in sorted((ROOT/"docker").glob("docker-*")):
        item = b.read(folder/"complete.json")["plan"]
        path = c.c.verify_group(folder,item)
        for i in range(len(item["cells"])):
            case = path/str(i)
            events = b.read(case/"events.json")
            v,q = vector(events,b.read(case/"observation.json")["window"]["end"])
            rows.append(dict(group=item["id"],y=0,v=v,q=q,x=b.project(b.read(case/"features.json")),
                             raw=b.sha(case/"capture/traffic.pcap")))
    if len({r["raw"] for r in rows})!=12:
        raise ValueError("Docker incomplete")
    return rows


if __name__=="__main__":
    with c.c.threadpool_limits(limits=1):
        for phase in c.PHASES[:-1]:
            data = load([phase])
            print(phase,len(data),flush=True)
            if phase=="diagnostic":
                report = historical_test(data)
                b.save(ROOT/"diagnostic.json",report)
                print(report["C5-R"]["f1"],flush=True)
