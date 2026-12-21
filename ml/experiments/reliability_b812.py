"""Независимые прогнозы, предсказание ошибок и политики P0–P7."""
import math

import numpy as np
from sklearn.model_selection import GroupKFold
from sklearn.neighbors import NearestNeighbors
from sklearn.linear_model import LogisticRegression

from ml.experiments.corpus_b812 import b, NAMES, COMPACT, old, historical
from ml.experiments import metrics_b812 as m

INDEX = {"R12":[0,1],"R13":[0,2],"meta":[0,1,2,3]}
POLICY = {"P2":"R1","P3":"R2","P4":"R3","P5":"R4","P6":"meta"}


def matrix(rows,fields=NAMES):
    if not set(fields)<=set(NAMES):
        raise ValueError("metadata")
    x = np.asarray([[r["v"][k] for k in fields] for r in rows],float)
    if np.isinf(x).any() or any(v is not None and not np.isfinite(v)
                              for r in rows for v in r["v"].values()):
        raise ValueError("nonfinite")
    return x


def model(x,y,kind):
    if len(set(y))!=2:
        raise ValueError("one class")
    return b.make_pipeline(b.transformer(),b.make_methods()[kind]).fit(x,y)


def base(rows):
    if any(r["phase"]!="training" for r in rows):
        raise ValueError("training only")
    x,y = matrix(rows),old.labels(rows)
    forest = model(x,y,"forest")
    z = forest[0].transform(x)
    return dict(D2=model(x,y,"logit"),D3=forest,neighbors=NearestNeighbors(n_neighbors=1).fit(z))


def signals(models,rows):
    x = matrix(rows)
    p = models["D3"].predict_proba(x)[:,1]
    linear = models["D2"].predict_proba(x)[:,1]
    dist = models["neighbors"].kneighbors(models["D3"][0].transform(x))[0][:,0]
    quality = np.array([max(float(r["q"]["flag"]),float(np.isnan(a).mean())) for r,a in zip(rows,x)])
    return p,np.column_stack([np.minimum(p,1-p),dist,quality,abs(p-linear)])


def out_of_fold(rows):
    groups = np.array([r["group"] for r in rows])
    z = np.empty((len(rows),4))
    pred = np.empty(len(rows))
    indices = np.zeros(len(rows),int)
    folds = []
    for train,test in GroupKFold(6).split(groups,groups=groups):
        if set(groups[train])&set(groups[test]):
            raise ValueError("shared group")
        local = base([rows[i] for i in train])
        pred[test],z[test] = signals(local,[rows[i] for i in test])
        indices[test] += 1
        folds.append(dict(fit=np.unique(groups[train]).tolist(),test=np.unique(groups[test]).tolist()))
    if not np.all(indices==1):
        raise ValueError("incomplete OOF")
    error = (pred>=.5)!=old.labels(rows)
    if error.sum()<30 or len(set(groups[error]))<10:
        raise ValueError("insufficient errors")
    return z,error.astype(int),dict(folds=folds,p=pred.tolist(),errors=int(error.sum()),
                                      groups=len(set(groups[error])))


def fit(rows):
    z,error,audit = out_of_fold(rows)
    models = base(rows)
    y = old.labels(rows)
    models["D4"] = model(matrix(rows,COMPACT),y,"logit")
    # Keep every positive. Restrict only the diversity of normal conditions.
    take = (y==1)|np.array([r["env"]==0 for r in rows])
    models["D6"] = model(matrix(rows)[take],y[take],"forest")
    normal = matrix(rows)[y==0]
    scale = b.transformer().fit(normal)
    norm = scale.transform(normal)
    center = np.median(norm,axis=0)
    models["D5"] = scale,center,float(np.quantile(np.mean(abs(norm-center),axis=1),.95))
    for k,j in INDEX.items():
        models[k] = model(z[:,j],error,"logit")
    return models,audit


def ranking(models,rows):
    p,z = signals(models,rows)
    scores = {"R"+str(j+1):v for j,v in enumerate(z.T)}
    scores.update({k:models[k].predict_proba(z[:,ix])[:,1] for k,ix in INDEX.items()})
    a = np.clip(p,1e-12,1-1e-12)
    scores.update(margin=1-abs(2*p-1),entropy=-a*np.log(a)-(1-a)*np.log(1-a))
    return p,scores


def calibrate(models,cal):
    if {r["phase"] for r in cal}!={"calibration"}:
        raise ValueError("calibration only")
    p,scores = ranking(models,cal)
    y = old.labels(cal)
    err = ((p>=.5)!=y).astype(int)
    cuts = {k:m.cutoffs(err,v) for k,v in scores.items()}
    models["platt"] = LogisticRegression().fit(p[:,None],y)
    groups = np.array([r["group"] for r in cal])
    loss = np.where(y==1,1-p,p)
    conformal = []
    for label in (None,0,1):
        maxima = [max(loss[(groups==g)&((y==label) if label is not None else True)]) for g in set(groups)]
        k = math.ceil(.9*(len(maxima)+1))
        conformal.append(float(sorted(maxima)[k-1]) if k<=len(maxima) else 1.)
    return dict(limits=cuts,conformal=conformal,threshold=.5,coverage=.8)


def conformal(rows,y,p,cuts):
    result = {}
    for key,lo,hi in [("pooled",cuts[0],cuts[0]),("conditional",cuts[1],cuts[2])]:
        chosen = np.column_stack([p<=lo,1-p<=hi])
        size = chosen.sum(1)
        correct = chosen[np.arange(len(y)),y]
        def rates(ix):
            return dict(n=int(ix.sum()),coverage=float(correct[ix].mean()),size=float(size[ix].mean()),
                        empty=float((size[ix]==0).mean()),ambiguous=float((size[ix]==2).mean()))
        env = np.array([r["env"] for r in rows])
        result[key] = dict(all=rates(np.ones(len(y),bool)),by_class=[rates(y==i) for i in (0,1)],
                           by_env={str(i):rates(env==i) for i in set(env)})
    return result


def outcome(alarm,accepted,quality,novel,conflict,error,records):
    """Отказ от имени класса не стирает сигнал. Нет численной оценки независимых источников."""
    return dict(deviation=bool(alarm),hypothesis=("SUSPICIOUS" if alarm else "BENIGN") if accepted else "UNKNOWN_BEHAVIOR",
                error_score=float(error),sufficient=not bool(quality),out_of_distribution=bool(novel),
                evidence=dict(raw_records=int(records),independent_sources=None,context=None),
                abstained=not bool(accepted),conflict=bool(conflict),
                reason=None if accepted else "insufficient" if quality else "conflict" if conflict else "error_score")


def predictions(models,rows,cuts,history=True):
    p,s = ranking(models,rows)
    pred = (p>=.5).astype(int)
    result = {"D0":(np.zeros(len(rows)),np.zeros(len(rows),int)),"D3":(p,pred)}
    if history:
        result["D1"] = old.predict({},rows,"C1")
        prior = historical()
        for k in ("C5","C6","C9"):
            result[k+"-R"] = old.predict(prior,rows,k)
    for k in ("D2","D4","D6"):
        v = models[k].predict_proba(matrix(rows,COMPACT if k=="D4" else NAMES))[:,1]
        result[k] = v,(v>=.5).astype(int)
    scale,center,t = models["D5"]
    dist = np.mean(abs(scale.transform(matrix(rows))-center),axis=1)
    result["D5"] = dist,(dist>t).astype(int)
    conflict = pred!=result["D2"][1]
    def high(k):
        return s[k]>cuts["limits"][k]["cuts"][4]
    for policy,k in POLICY.items():
        reject = conflict if policy=="P5" else (s[k]>=1) if policy=="P4" else high(k)
        result[policy] = p,np.where(reject,-1,pred)
    states = []
    for i,r in enumerate(rows):
        good = result["P6"][1][i]!=-1 and not r["q"]["flag"] and not conflict[i]
        states.append(outcome(pred[i],good,r["q"]["flag"],high("R2")[i],conflict[i],s["meta"][i],r["q"]["records"]))
    result["P7"] = p,np.where([not v["abstained"] for v in states],pred,-1)
    return result,s,states


def evaluate(models,rows,cuts):
    y = old.labels(rows)
    pred,s,states = predictions(models,rows,cuts)
    p,d = pred["D3"]
    err = (d!=y).astype(int)
    measures = {}
    for k,(v,decision) in pred.items():
        measures[k] = m.metric(y,v,decision,k not in ("D0","D1","D5"))
        if k.startswith("P"):
            measures[k]["correct_rejected"] = int(sum((decision==-1)&(err==0)))
    reliability = {k:dict(m.error_metrics(err,v,k in INDEX or k=="R1"),
                          operating=m.operating(err,v,cuts["limits"][k])) for k,v in s.items()}
    calibrated = models["platt"].predict_proba(p[:,None])[:,1]
    return dict(metrics=measures,rank=reliability,states=states,calibrated=m.calibration(y,calibrated),
                conformal=conformal(rows,y,p,cuts["conformal"]),
                scores={k:v.tolist() for k,v in s.items()},
                predictions={k:[v.tolist(),dec.tolist()] for k,(v,dec) in pred.items()},
                y=y.tolist(),groups=[r["group"] for r in rows],env=[r["env"] for r in rows],
                gen=[r["gen"] for r in rows],raw=[r["raw"] for r in rows])
