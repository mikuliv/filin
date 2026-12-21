"""Адаптер B4 для групп синтетической телеметрии и штатных HTTP-захватов."""
import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import sys
import time

import psutil

from ml.experiments import campaign_b47 as c
from ml.experiments.campaign_b47 import b, lab

ROOT = lab.ROOT / ".filin-engineering/b812"
DOC = lab.ROOT / "docs/research"
SPEC = b.read(DOC/"b812-design.json")
AMEND = b.read(DOC/"b812-design-v1.1.json")
LOCK = DOC/"b812-lock.json"
PHASES = list(SPEC["groups"])
KINDS = ("network.flow","http.request","dns.query","auth.attempt")


def code():
    return {p.name:hashlib.sha256(p.read_text("utf8").encode()).hexdigest()
            for p in Path(__file__).parent.glob("*_b812.py") if p.name != "report_b812.py"}


def plan(phase):
    total = sum(SPEC["groups"][p] for p in PHASES[:PHASES.index(phase)])
    for i in range(SPEC["groups"][phase]):
        gen = 2 if phase=="holdout" and i>=24 else i//6%2
        yield dict(id=f"{phase}-{i:03}", index=total+i, env=i%6, gen=gen, phase=phase,
                   family=(i//12+i%2)%2, seed=SPEC["seed"]+total+i,
                   design=b.canonical_digest([SPEC,AMEND]), adapter=code()[Path(__file__).name])


def simulate(item):
    """Только локальные записи, без сетевого ввода-вывода. Одна строка — один сеанс."""
    rng = random.Random(item["seed"])
    env,gen = item["env"],item["gen"]
    base = 1609459200+item["index"]*86400
    jitter = rng.uniform(.7,1.3)
    bias = rng.uniform(-.08,.08)
    labels = [0,1]*(SPEC["size"]//2)
    rng.shuffle(labels)
    for i,y in enumerate(labels):
        start = base + 600*i
        n = rng.randint(4,8) + (env%3)*2
        scale = (.05,.25,1.)[env%3]*jitter
        # Разные модели интервалов и размеров, обе метки используют одну схему.
        if gen==0:
            gaps = [rng.expovariate(1/scale) for _ in range(n)]
        elif gen==1:
            gaps = [scale*rng.lognormvariate(-.1,.65) for _ in range(n)]
        else:
            gaps = [scale*rng.uniform(.1,.45)*(8 if j%3==0 else 1) for j in range(n)]
        level = rng.betavariate(4,2) if y else rng.betavariate(2,5)
        if item["phase"]=="holdout" and not y:
            level += .09
        noise = min(.94,max(.015,level+bias+.04*(env>=3)))
        family = item["family"]
        session, ts = [], start
        peers = rng.randint(1,3) + int(env>=3)
        for j,gap in enumerate(gaps):
            ts += gap
            service = rng.randrange(peers)
            session.append(dict(ts=round(ts,6),service=service,
                volume=rng.randint(120,2000)*(gen+1),fail=rng.random()<.30*noise,
                resource=rng.randrange(1+int(noise*8)),error=rng.random()<noise*(.45 if family else .75),
                domain=rng.randrange(1+int(noise*5)),missing=rng.random()<noise*.32,
                user=rng.randrange(1+int(noise*4)),denied=rng.random()<noise*(.85 if family else .42)))
        yield session,y


def events(item, session, raw):
    """События с проверяемой ссылкой на сохранённое окно и отдельной шкалой времени."""
    src = f"10.80.{item['index']}.1"
    result = []
    for j,r in enumerate(session):
        dest = f"10.81.{item['index']}.{r['service']+1}"
        svc = lab._entity_id("service", dest)
        payloads = [dict(source=dict(ip=src,port=30000+j),destination=dict(ip=dest,port=8080),
                         transport="tcp",bytes=r["volume"],packets=5,connection_state="REJ" if r["fail"] else "SF"),
                    dict(method="GET",host="filin.test",path="/resource/"+str(r["resource"]),
                         status_code=404 if r["error"] else 200,response_bytes=r["volume"],request_bytes=0),
                    dict(question_name=f"s{r['domain']}.filin.test",question_type="A",
                         response_code="NXDOMAIN" if r["missing"] else "NOERROR",
                         answers=[] if r["missing"] else [dest]),
                    dict(account_entity_id=lab._entity_id("account",[src,r["user"]]),
                         authentication_type="synthetic",success=not r["denied"],target_service_entity_id=svc)]
        for idx,(kind,payload) in enumerate(zip(KINDS,payloads)):
            payload["namespace"] = kind
            failed = r[("fail","error","missing","denied")[idx]]
            ev = lab._event(kind,r,raw,len(result),j,payload,src,dest,"observe",
                            "failure" if failed else "success","synthetic",target_service_id=svc)
            ev["temporal"]["ingest_timestamp"] = lab._iso(r["ts"]+.002)
            ev["temporal"]["ordering"]["domain"] = "synthetic-b812"
            ev["source"].update(source_type="synthetic",source_product="filin_simulation",
                                source_component=kind,collector="b812")
            prov = ev["provenance"]
            prov["source_record_id"] += ":"+kind
            for stage in prov["transformation_chain"]:
                stage["component"] = "filin.b812"
            result.append(lab.validate_normalized_event(lab.with_digest(ev,id_field="event_id",id_prefix="evt")))
    return result


def observe(events,raw):
    times = [lab.parse_time(x["temporal"]["event_timestamp"]) for x in events]
    obs = lab.with_digest(dict(schema_version="observation_bundle_v1",
        window=dict(start=lab.to_iso(min(times)),end=lab.to_iso(max(times)),ordering_domain="synthetic-b812"),
        temporal_summary=dict(event_time=lab.to_iso(max(times)),ingest_time=events[-1]["temporal"]["ingest_timestamp"]),
        event_refs=[dict(event_id=x["event_id"],canonical_digest=x["canonical_digest"]) for x in events],
        entity_refs=[],aggregation=dict(method="synthetic_window",builder="b812",builder_version="1",
                                        causal=True,event_count=len(events)),
        telemetry_capability_refs=sorted(set(x["event_type"] for x in events)),
        raw_evidence_refs=[dict(evidence_id=raw["evidence_id"],sha256=raw["sha256"])],
        feature_generation_refs=[],correlation_context=dict(correlation_keys=["source.ip"],parent_bundle_refs=[]),
        ground_truth_included=False),id_field="bundle_id",id_prefix="obs")
    b.validate_observation_bundle(obs,events=events)
    return obs


def read_window(folder,i,item):
    path = folder/f"{i}.json"
    raw = lab._raw_ref(path,item["id"]+"/"+path.name,"jsonl")
    ev = events(item,b.read(path),raw)
    return ev, observe(ev,raw)


def verify(item,replay=False):
    folder = ROOT/item["id"]
    meta = b.read(folder/"complete.json")
    if meta["plan"]!=item or meta["files"]!=c.digest(folder/"data"):
        raise ValueError("damaged or incompatible group "+item["id"])
    if replay:
        truth = b.read(folder/"data/truth.json")
        for i,(session,y) in enumerate(simulate(item)):
            if session!=b.read(folder/f"data/{i}.json") or y!=truth[i]:
                raise ValueError("simulation mismatch")
    return meta


def resource(seconds):
    size = sum(f.stat().st_size for f in ROOT.rglob("*") if f.is_file())
    if (size>29_900_000_000 or seconds>43100 or shutil.disk_usage(ROOT).free<25_100_000_000
            or psutil.virtual_memory().available*.6<2_000_000_000):
        raise RuntimeError("budget")
    return size


@contextmanager
def exclusive():
    ROOT.mkdir(exist_ok=True,parents=True)
    guard = ROOT/"active"
    guard.mkdir()
    try:
        (guard/"pid").write_text(str(os.getpid()))
        yield
    finally:
        (guard/"pid").unlink(missing_ok=True)
        guard.rmdir()


def run(phases,count=200):
    with exclusive():
        prior = sum(b.read(p)["seconds"] for p in ROOT.glob("*/attempt*.json"))
        start = time.monotonic()
        for phase in phases:
            if phase=="holdout":
                lock = b.read(LOCK)
                committed = c.subprocess.check_output(["git","show","HEAD:docs/research/b812-lock.json"])
                if json.loads(committed)!=lock or code()!=lock["code"]:
                    raise ValueError("unlocked")
            for item in plan(phase):
                folder = ROOT/item["id"]
                if (folder/"complete.json").exists():
                    verify(item)
                    continue
                if count<=0 or (ROOT/"pause").exists():
                    return
                resource(time.monotonic()-start+prior)
                folder.mkdir(exist_ok=True)
                stamp = folder/("attempt-"+c.uuid.uuid4().hex+".json")
                path = folder/"data"
                if path.exists():
                    path.rename(folder/("interrupted-"+stamp.stem))
                path.mkdir()
                begin,cpu = time.monotonic(),time.process_time()
                state = dict(seconds=0,status="started")
                b.save(stamp,state)
                try:
                    truth = []
                    for i,(session,y) in enumerate(simulate(item)):
                        b.save(path/f"{i}.json",session)
                        truth.append(y)
                    b.save(path/"truth.json",truth)
                    state.update(seconds=time.monotonic()-begin,cpu=time.process_time()-cpu,
                                 rss=psutil.Process().memory_info().rss,status="complete")
                    b.save(folder/"complete.json",dict(plan=item,files=c.digest(path),**state))
                    count -= 1
                except BaseException as ex:
                    state.update(status="interrupted",error=type(ex).__name__,seconds=time.monotonic()-begin)
                    raise
                finally:
                    b.save(stamp,state)


def docker_control():
    """Повторное использование штатного захвата B4 с отдельным каталогом."""
    with exclusive():
        old = c.ROOT
        try:
            c.ROOT = ROOT/"docker"
            c.ROOT.mkdir(exist_ok=True)
            for i in range(3):
                item = dict(id=f"docker-{i}",env=i,phase="diagnostic",
                            cells=[[p,5+i,30,bool(i%2)] for p in ("navigate","retry","sync","mixed")])
                resource(0)
                c.execute(item,time.monotonic()+300)
                c.verify_group(c.ROOT/item["id"],item,True)
        finally:
            c.ROOT = old


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action",choices="plan preflight dry-run pilot run pause resume status verify replay summarize docker".split())
    parser.add_argument("phase",choices=PHASES+["main","all"],default="main",nargs="?")
    parser.add_argument("--groups",type=int,default=200)
    args = parser.parse_args()
    action = args.action
    phases = {"main":PHASES[1:-1],"all":PHASES}.get(args.phase,[args.phase])
    ROOT.mkdir(exist_ok=True,parents=True)
    if action=="pilot":
        phases = ["pilot"]
    if action=="pause":
        (ROOT/"pause").touch()
        return
    if action=="preflight":
        print(c.preflight(),resource(0))
    if action=="docker":
        return docker_control()
    if action in ("pilot","run","resume"):
        if args.phase=="all":
            parser.error("run separately")
        if action=="resume":
            (ROOT/"pause").unlink(missing_ok=True)
        run(phases,args.groups)
    seen = set()
    for phase in phases:
        items = list(plan(phase))
        done = []
        for item in items:
            if (ROOT/item["id"]/"complete.json").exists():
                info = verify(item,action=="replay")
                done.append(info)
                for k,v in info["files"].items():
                    if k!="truth.json":
                        if v in seen:
                            raise ValueError("duplicate window")
                        seen.add(v)
        print(phase,len(items),len(done),sum(r["seconds"] for r in done),len(items)*SPEC["size"])
    print("bytes",resource(0))


if __name__=="__main__":
    main()
