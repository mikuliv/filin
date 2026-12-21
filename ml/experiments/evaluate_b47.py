"""Воспроизводимое сравнение B7. fit не принимает контрольные строки."""
import json
import sys
import time
import hashlib
from pathlib import Path

import numpy as np
from threadpoolctl import threadpool_limits

from ml.experiments import audit_b47 as a, campaign_b47 as c, shortcut_b47 as s
from ml.experiments.behavior_b47 import features, FIELDS, BLOCKS, COMPACT
from ml.experiments.normal_http_b import b, load_models, MODELS

ROOT = c.ROOT
PUBLIC = Path("docs/research/detection-b47-results.json")
IDS = ["C"+str(i) for i in range(10)]
LOSS = [0,5,10,20,30,50,70]


def enrich(rows):
    for r in rows:
        r["v"], r["q"] = features(r["events"], r["end"])
    return rows


def matrix(rows, fields):
    x = np.asarray([[r["x" if "." in k else "v"][k] for k in fields] for r in rows], float)
    if np.isinf(x).any():
        raise ValueError("infinite input")
    return x


def labels(rows):
    return np.array([r["y"] for r in rows], int)


def metrics(y, scores, decisions, probabilistic=True):
    y, p, d = np.asarray(y), np.asarray(scores), np.asarray(decisions)
    if probabilistic:
        b.probability(p)
    raw = b.classify(y, p, d)
    accepted = d != -1
    tn,fp,fn,tp = (int(sum((y == truth) & (d == decision)))
                   for truth in (0,1) for decision in (0,1))
    out = dict(n=len(y), tn=tn, fp=fp, fn=fn, tp=tp, abstain=int(sum(~accepted)),
               coverage=raw["coverage"], risk=raw["risk"], reject=1-raw["coverage"],
               fpr=raw["fpr"], recall=raw["recall"], false_per_1000=1000*fp/len(y),
               correct_all=(tp+tn)/len(y), missed_all=int(sum((d!=1)&(y==1))),
               accepted_f1=None, brier=None, precision=None, f1=None)
    if len(set(y)) == 2:
        for k in ("roc","ap","fnr","precision","specificity"):
            out[k] = raw[k]
        if accepted.all():
            for k in ("f1","weighted","balanced","mcc"):
                out[k] = raw[k]
        if len(set(y[accepted])) == 2:
            out["accepted_f1"] = b.metrics.f1_score(y[accepted], d[accepted], average="macro")
    if probabilistic:
        conf = np.maximum(p,1-p)
        pred = p >= .5
        errors = pred != y
        curve = []
        for threshold in (.5,.6,.7,.8,.9,.95,.99,1.):
            take = conf >= threshold
            curve.append(dict(threshold=threshold, coverage=float(take.mean()),
                              risk=float(errors[take].mean()) if take.any() else None,
                              correct_rejected=int(sum(~errors & ~take)),
                              alarms=int(sum(pred & take)), accepted=int(sum(take))))
        out.update(confidence=float(conf.mean()), curve=curve,
                   confident_errors=int(sum(errors & (conf >= .9))))
        if len(set(y)) == 2:
            cal = b.calibration(y, p, np.zeros(len(y),bool))
            out.update({k:cal[k] for k in ("brier","ece","nll","bins")})
            order = np.argsort(-conf)
            stops = np.flatnonzero(np.r_[np.diff(conf[order])!=0,True])+1
            out["aurc"] = float(np.sum(np.diff(np.r_[0,stops])*np.cumsum(errors[order])[stops-1]/stops)/len(y))
    return out


def train(rows, fields, method):
    if not rows or any(r["split"] not in ("train","training") for r in rows):
        raise ValueError("nontraining split")
    model = b.make_pipeline(b.transformer(), b.make_methods()[method])
    model.fit(matrix(rows,fields), labels(rows))
    return model, list(fields)


def fit(rows):
    if any(r["split"] not in ("train","training") for r in rows):
        raise ValueError("development or holdout in fit")
    old = load_models()
    names = old["logit"][1]
    result = {"C2":old["logit"], "C3":old["forest"]}
    for name, fields, method in [("C4",names,"logit"),("C5",names,"forest"),
                                 ("C6",FIELDS,"logit"),("C7",FIELDS,"forest"),("C9",COMPACT,"logit")]:
        result[name] = train(rows, fields, method)
    result["C0"] = int(labels(rows).mean() > .5)
    normal = [r for r in rows if not r["y"]]
    scaled = b.transformer().fit(matrix(normal, FIELDS))
    z = scaled.transform(matrix(normal, FIELDS))
    med = np.median(z,axis=0)
    distance = np.mean(abs(z-med),axis=1)
    result["C8"] = scaled, med, float(np.quantile(distance,.95))
    return result


def predict(models, rows, key):
    if key == "C1":
        return tuple(np.asarray([r["native"][i] for r in rows]) for i in (0,1))
    if key == "C0":
        p = np.full(len(rows),models[key],float)
    elif key == "C8":
        prep, med, threshold = models[key]
        p = np.mean(abs(prep.transform(matrix(rows,FIELDS))-med),axis=1)
        return p, (p > threshold).astype(int)
    else:
        model, names = models[key]
        p = model.predict_proba(matrix(rows,names))[:,1]
    return p, (p >= .5).astype(int)


def summarize(rows, p, d, prob):
    y = labels(rows)
    out = metrics(y,p,d,prob)
    runs = sorted({r["group"] for r in rows})
    out["groups"] = len(runs)
    out["fp_per_run"] = out["fp"]/len(runs)
    out["by_run"] = {}
    for g in runs:
        mask = np.array([r["group"] == g for r in rows])
        out["by_run"][g] = [int(sum(mask)),int(sum(mask & (d==1)&(y==0))),int(sum(mask & (d==-1)))]
    out.update(scores=p.tolist(), decisions=d.tolist())
    return out


def compare(models, rows):
    return {key:summarize(rows,*predict(models,rows,key),key not in ("C0","C1","C8")) for key in IDS}


def ablate(train_rows, val):
    old = [r for r in train_rows if r["split"] == "train"]
    original = sorted(old[0]["x"])
    trimmed = [k for k in original if not any(w in k.lower() for w in
               ("count","duration","rate","interval","byte","packet","total","unique","flow"))]
    sets = {**BLOCKS, "all":FIELDS, "compact":COMPACT, "trimmed":trimmed,
            **{"no_"+k:[n for n in FIELDS if n not in group] for k,group in BLOCKS.items()}}
    result = {}
    for k, fs in sets.items():
        spec = train(train_rows,fs,"logit")
        p, d = predict({"ab":spec},val,"ab")
        result[k] = summarize(val,p,d,True)
    for method in ("logit","forest"):
        p,d = predict({"ab":train(old,FIELDS,method)},val,"ab")
        result["original_"+method] = summarize(val,p,d,True)
    return result


def damaged(rows, level, mode):
    result = []
    rng = np.random.default_rng(4711)
    for r in rows:
        ev = sorted(r["events"],key=lambda e:e["temporal"]["event_timestamp"])
        count = round(len(ev)*level/100)
        if mode == "random":
            remove = set(rng.permutation(len(ev))[:count])
        elif mode == "block":
            start = int(rng.integers(len(ev)-count+1))
            remove = set(range(start,start+count))
        elif mode in ("http.request","network.flow","auth.attempt"):
            remove = {i for i,e in enumerate(ev) if e["event_type"] == mode}
        elif mode in BLOCKS:
            remove = set()
        else:
            raise ValueError(mode)
        kept = [e for i,e in enumerate(ev) if i not in remove]
        v,q = features(kept,r["end"])
        if mode in BLOCKS:
            v.update(dict.fromkeys(BLOCKS[mode]))
            q["flag"] = True
        result.append(dict(r,v=v,q=q,removed=len(remove)))
    return result


def stress(models, rows):
    result = {}
    for mode in ("random","block","http.request","network.flow","auth.attempt",*BLOCKS):
        result[mode] = {}
        for level in LOSS if mode in ("random","block") else [100]:
            altered = damaged(rows,level,mode)
            bad = np.array([r["q"]["flag"] for r in altered])
            p,d = predict(models,altered,"C6")
            out = summarize(altered,p,d,True)
            out["flag"] = float(bad.mean())
            out["lost"] = sum(r["removed"] for r in altered)
            out["filtered"] = metrics(labels(rows),p,np.where(bad,-1,d),False)
            result[mode][str(level)] = out
    return result

def uncertainty(models, train_rows, val, cal):
    p,d = predict(models,val,"C6")
    calibrated,params = b.calibrate(predict(models,cal,"C6")[0], labels(cal), p)
    result = {k:summarize(val,x,(x>=.5).astype(int),True) for k,x in calibrated.items()}
    prep = models["C6"][0][0]
    z = prep.transform(matrix(train_rows,FIELDS))
    target = prep.transform(matrix(val,FIELDS))
    radius = np.linalg.norm(z,axis=1)
    filters = dict(novelty=np.linalg.norm(target,axis=1)>np.quantile(radius,.95),
                   quality=np.array([r["q"]["flag"] for r in val]),
                   conflict=d!=predict(models,val,"C7")[1],
                   insufficient=np.array([r["q"]["n"]<4 for r in val]),
                   confidence=np.maximum(p,1-p)<.8)
    policies = {}
    for k, drop in filters.items():
        for prefix, reject in [("",drop),("confidence_plus_",drop|filters["confidence"])]:
            policies[prefix+k] = dict(metrics(labels(val),p,np.where(reject,-1,d),False),
                                      correct_rejected=int(sum(reject & (labels(val)==d))))
    return dict(calibration=result, parameters=params, policies=policies)


def transfer(train_rows):
    results = {}
    for column in ("group","family","generator","config"):
        trials = []
        for value in sorted({str(r[column]) for r in train_rows}):
            test = [r for r in train_rows if str(r[column]) == value]
            remaining = [r for r in train_rows if str(r[column]) != value]
            # Families and generators can occur in every B1 cluster.
            groups = {r["group"] for r in test}
            remaining = [r for r in remaining if r["group"] not in groups]
            if len(set(labels(remaining))) < 2:
                trials.append(dict(name=value, unavailable="training support"))
                continue
            p,d = predict({"C6":train(remaining,FIELDS,"logit")},test,"C6")
            trials.append(dict(name=value, **summarize(test,p,d,True)))
        results[column] = trials
    return results


def split(rows):
    a.check(rows)
    if any(r["split"]=="holdout" for r in rows):
        raise ValueError("premature holdout")
    return [[r for r in rows if r["split"] in keys] for keys in
            (("train","training"),("dev","validation"),("calibration",))]


def fingerprints(models):
    result = {}
    for key in IDS:
        if key in ("C0","C1"):
            continue
        if key == "C8":
            prep, med, cut = models[key]
            factors = [med.tolist(), cut]
        else:
            model, fields = models[key]
            prep, estimator = model
            factors = [fields, estimator.get_params(), estimator.classes_.tolist()]
            if hasattr(estimator, "coef_"):
                factors.extend([estimator.coef_.tolist(), estimator.intercept_.tolist()])
            else:
                for tree in estimator.estimators_:
                    factors.append([getattr(tree.tree_, k).tolist() for k in
                                    ("children_left","children_right","feature","threshold","value")])
        factors.extend([prep[0].statistics_.tolist(), prep[1].mean_.tolist(), prep[1].scale_.tolist()])
        result[key] = b.canonical_digest({"parameters":factors})
    return result


def freeze():
    if c.LOCK.exists() or any(ROOT.glob("holdout-*")):
        raise ValueError("already locked or holdout present")
    rows = b.read(ROOT/"development.json")
    train_rows,val,cal = split(rows)
    enrich(train_rows+val+cal)
    start = time.perf_counter()
    models = fit(train_rows)
    train_seconds = time.perf_counter()-start
    timings = {}
    for key in IDS:
        if key == "C1":  # native decisions were computed during extraction
            continue
        times = []
        for r in val:
            now = time.perf_counter_ns()
            predict(models,[r],key)
            times.append(time.perf_counter_ns()-now)
        timings[key] = b.describe_time(times)
    base = compare(models,val)
    again = fit(train_rows)
    if fingerprints(models)!=fingerprints(again) or not b.compare(base,compare(again,val)):
        raise ValueError("nonrepeatable")
    result = dict(validation=base, ablation=ablate(train_rows,val), shifts=stress(models,val),
                  uncertainty=uncertainty(models,train_rows,val,cal), transfer=transfer(train_rows),
                  timings=timings, train_seconds=train_seconds, rss=b.psutil.Process().memory_info().rss,
                  validation_ids=[r["session"] for r in val])
    b.save(ROOT/"trial.json",result)
    lock = dict(protocol=b.sha(c.PROTOCOL), development=b.sha(ROOT/"development.json"),
                trial=b.sha(ROOT/"trial.json"), shortcut=b.sha(ROOT/"shortcut.json"),
                code={p.name:hashlib.sha256(p.read_bytes().replace(b"\r\n",b"\n")).hexdigest()
                      for p in Path(__file__).parent.glob("*_b47.py") if p.name != "report_b47.py"},
                models=fingerprints(models), original=MODELS,
                training=[r["pcap"] for r in train_rows], calibration=[r["pcap"] for r in cal],
                fields=list(FIELDS), compact=list(COMPACT), threshold=.5, selective=.8,
                candidates=["C4","C5","C6","C7","C8","C9"], seed=b.SEED)
    text = json.dumps(lock,ensure_ascii=False,indent=2,sort_keys=True)
    c.LOCK.write_text(text+"\n", encoding="utf8",newline="\n")
    print({k:(v["f1"],v["fpr"]) for k,v in base.items()})


def locked():
    lock = b.read(c.LOCK)
    for k in ("development","trial","shortcut"):
        if b.sha(ROOT/(k+".json")) != lock[k]:
            raise ValueError("changed "+k)
    for name,digest in lock["code"].items():
        if hashlib.sha256(Path(__file__).with_name(name).read_bytes().replace(b"\r\n",b"\n")).hexdigest()!=digest:
            raise ValueError("changed "+name)
    rows = b.read(ROOT/"development.json")
    train_rows,val,_ = split(rows)
    models = fit(enrich(train_rows))
    if (fingerprints(models)!=lock["models"] or lock["protocol"]!=b.sha(c.PROTOCOL)
            or not b.compare(compare(models,enrich(val)),b.read(ROOT/"trial.json")["validation"])):
        raise ValueError("model mismatch")
    return models,rows


def evaluate(repeat=False):
    models, development = locked()
    mark = ROOT/"opened.json"
    if not repeat and c.subprocess.check_output(["git","show","HEAD:"+c.LOCK.relative_to(c.lab.ROOT).as_posix()]) != c.LOCK.read_bytes().replace(b"\r\n", b"\n"):
        raise ValueError("uncommitted lock")
    if mark.exists() != repeat:
        raise ValueError("use replay only after opening")
    folders = [ROOT/item["id"]/"complete.json" for item in c.plan("holdout")]
    inputs = [b.sha(p) for p in folders]
    if repeat:
        if inputs != b.read(mark)["inputs"] or b.read(mark)["lock"] != b.sha(c.LOCK):
            raise ValueError("changed holdout")
    else:
        with mark.open("x", encoding="utf8") as f:
            json.dump(dict(inputs=inputs,time=c.lab.utc_now(),lock=b.sha(c.LOCK)),f)
    test = enrich(a.collect("holdout"))
    audit = a.check(development+test)
    if audit["overlaps"]:
        raise ValueError("time overlap")
    summary = compare(models,test)
    factors = {}
    for key, entry in summary.items():
        p = np.array(entry["scores"])
        d = np.array(entry["decisions"])
        factors[key] = dict(pairs=s.contrasts(test,d), associations=s.associations(test,d),
                            by_env=[int(sum(v==1 for v,r in zip(d,test) if r["config"]==i)) for i in range(4)],
                            novel=[int(v==1) for v,r in zip(d,test) if r["family"] in ("upgrade","batch")],
                            confident=[float(max(x,1-x)) for x,v in zip(p,d) if v==1]
                            if key not in ("C0","C1","C8") else [])
    diffs = {}
    for k,ref in [("C4","C2"),("C5","C3"),("C6","C4"),("C7","C5"),("C7","C6")]:
        diffs[k+"-"+ref] = s.interval([(v[1]-summary[ref]["by_run"][g][1])/v[0]
                                       for g,v in summary[k]["by_run"].items()])
    snapshot = dict(audit=audit, holdout=summary, factors=factors, diffs=diffs,
                    ids=[r["session"] for r in test],
                    holdout_rows=[dict(session=r["session"], group=r["group"], cell=r["cell"],
                                       config=r["config"], family=r["family"], pcap=r["pcap"],
                                       values=r["v"], quality=r["q"], duration=r["duration"],
                                       native=r["native"], reasons=r["refusal"]["reasons"]) for r in test])
    file = ROOT/"evaluation.json"
    if repeat and file.exists():
        if not b.compare(snapshot,b.read(file)):
            raise ValueError("evaluation changed")
        print("replay OK")
        return
    b.save(file,snapshot)
    print({k:v["fp"] for k,v in summary.items()})


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        {"freeze":freeze, "open":evaluate, "replay":lambda:evaluate(True)}[sys.argv[1]]()
