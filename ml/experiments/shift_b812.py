"""Разделение по происхождению, диагностика переноса, ухудшение наблюдений."""
import time
from collections import Counter
import numpy as np
from scipy.stats import ks_2samp
from sklearn.model_selection import GroupKFold, StratifiedGroupKFold, LeaveOneGroupOut, cross_val_predict

from ml.experiments import reliability_b812 as r, corpus_b812 as data, metrics_b812 as m
from ml.experiments.campaign_b812 import b, ROOT, plan, read_window, KINDS


def score(y,p):
    return m.metric(y,p,(p>=.5).astype(int))


def transfer(rows):
    x,y = r.matrix(rows),r.old.labels(rows)
    g = np.array([a["group"] for a in rows])
    out = {}
    for key in ("fold","stratified","group","gen","env","family"):
        split = GroupKFold(6) if key=="fold" else StratifiedGroupKFold(6) if key=="stratified" else LeaveOneGroupOut()
        groups = g if key in ("fold","stratified") else [a[key] for a in rows]
        p = np.zeros(len(rows))
        parts = []
        for train,test in split.split(x,y,groups):
            if set(g[train])&set(g[test]) or len(set(y[train]))<2:
                raise ValueError("invalid transfer")
            p[test] = r.model(x[train],y[train],"logit").predict_proba(x[test])[:,1]
            parts.append(dict(groups=np.unique(g[test]).tolist(),f1=score(y[test],p[test])["f1"]))
        out[key] = dict(metrics=score(y,p),folds=parts)
    return out


def origin(rows):
    groups = np.array([a["group"] for a in rows])
    result = {}
    for k in ("gen","env","family","phase"):
        y = np.array([a[k] for a in rows])
        if len(set(y))<2:
            continue
        result[k] = {}
        for name,fields in dict(full=r.NAMES,compact=r.COMPACT,**data.BLOCKS).items():
            model = b.make_pipeline(b.transformer(),b.make_methods()["logit"])
            cv = StratifiedGroupKFold(4,shuffle=True,random_state=812)
            pred = cross_val_predict(model,r.matrix(rows,fields),y,groups=groups,cv=cv)
            result[k][name] = float(b.metrics.balanced_accuracy_score(y,pred))
            if name=="full":
                # Macro recall within each group (one origin per group).
                hits = [float((pred[groups==i]==y[groups==i]).mean()) for i in np.unique(groups)]
                rng = np.random.default_rng(812)
                result[k]["group_ci"] = m.bounds(rng.choice(hits,(2000,len(hits))).mean(1))
        result[k]["chance"] = 1/len(set(y))
    return result


def shift(train,test):
    out = {}
    for k,a,bx in zip(r.NAMES,r.matrix(train).T,r.matrix(test).T):
        x,z = a[np.isfinite(a)],bx[np.isfinite(bx)]
        out[k] = dict(missing=float(np.isnan(bx).mean()-np.isnan(a).mean()),
                      ks=float(ks_2samp(x,z,method="asymp").statistic) if len(x)*len(z) else None,
                      medians=[float(np.median(v)) if len(v) else None for v in (x,z)])
    return dict(columns=out,origin=origin(train+test)["phase"],
                prevalence=float(r.old.labels(test).mean()-r.old.labels(train).mean()))


def subset(rows,events,mode,level=0,seed=0):
    """Фиксированные маски. Оценщик имеет доступ только к оставшимся событиям."""
    result = []
    rng = np.random.default_rng(812+seed)
    for row,seq in zip(rows,events,strict=True):
        n = len(seq)
        k = round(n*level/100)
        if mode=="random":
            drop = set(rng.permutation(n)[:k])
            selected = [e for i,e in enumerate(seq) if i not in drop]
        elif mode=="block":
            i = int(rng.integers(n-k+1))
            selected = seq[:i]+seq[i+k:]
        elif mode in data.MASKS:
            selected = [e for e in seq if str(KINDS.index(e["event_type"])) in mode]
        elif mode=="duplicate":
            selected = seq+seq[:3]
        elif mode=="reverse":
            selected = seq[::-1]
        elif mode=="short":
            selected = seq[:1]
        elif mode=="partial":
            selected = [e for i,e in enumerate(seq) if e["event_type"]!="http.request" or i<n//2]
        elif mode in data.BLOCKS or mode=="clock":
            selected = seq
        else:
            raise ValueError(mode)
        v,q = data.vector(selected,row["end"])
        absent = data.BLOCKS.get(mode,("rate","gap_median","gap_mad_ratio") if mode=="clock" else ())
        if absent:
            v.update(dict.fromkeys(absent))
            q["flag"] = True
        result.append(dict(row,v=v,q=q))
    return result


def degradation(models,rows,cuts):
    if {a["phase"] for a in rows}!={"internal"}:
        raise ValueError("internal only")
    groups = {item["index"]:item for item in plan("internal")}
    events = []
    for row in rows:
        item = groups[row["group"]]
        events.append(read_window(ROOT/item["id"]/"data",row["slot"],item)[0])
    out = {}
    for mode in ("random","block",*data.MASKS,"reverse","duplicate","short","partial","clock",*data.BLOCKS):
        stochastic = mode in ("random","block")
        results = []
        for level in ([0,5,10,20,30,40,50,60,70] if stochastic else [0]):
            for seed in range(3 if stochastic and level else 1):
                start = time.perf_counter()
                altered = subset(rows,events,mode,level,seed)
                pred,z,states = r.predictions(models,altered,cuts,False)
                elapsed = time.perf_counter()-start
                y = r.old.labels(rows)
                p,d = pred["D3"]
                results.append(dict(level=level,seed=seed,ms=1000*elapsed/len(y),
                                    f1=score(y,p)["f1"],compact=score(y,pred["D4"][0])["f1"],
                                    confidence=float(np.maximum(p,1-p).mean()),
                                    estimated=float(z["meta"].mean()),risk=float((d!=y).mean()),
                                    flag=float(np.mean([v["q"]["flag"] for v in altered])),
                                    coverage=float((pred["P6"][1]!=-1).mean()),
                                    preserved=int(sum((pred["P7"][1]==-1)&(d==1)&(y==1))),
                                    available=float(np.isfinite(r.matrix(altered)).mean())))
        out[mode] = results
        print(mode,flush=True)
    return out
