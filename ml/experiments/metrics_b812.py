"""Оценка на полном знаменателе и на принятых решениях."""
import numpy as np
from sklearn import metrics as sk

COVER = (.2,.4,.6,.7,.8,.9,.95,1.)


def fraction(n,d):
    return float(n/d) if d else None


def arrays(y,p):
    y,p = np.asarray(y),np.asarray(p,float)
    if not len(y) or y.shape!=p.shape or y.ndim!=1 or not np.isfinite(p).all() or not set(y)<={0,1}:
        raise ValueError("invalid observations")
    return y.astype(int),p


def calibration(y,p):
    y,p = arrays(y,p)
    if (p<0).any() or (p>1).any():
        raise ValueError("invalid probability")
    bins = []
    for k in range(10):
        ix = np.minimum((10*p).astype(int),9)==k
        if ix.any():
            bins.append([k,int(ix.sum()),float(p[ix].mean()),float(y[ix].mean())])
    return dict(bins=bins,brier=float(np.mean((p-y)**2)),nll=float(sk.log_loss(y,p,labels=[0,1])),
                ece=sum(n*abs(a-b) for _,n,a,b in bins)/len(y))


def metric(y,p,d,prob=True):
    y,p = arrays(y,p)
    d = np.asarray(d)
    if d.shape!=y.shape or not set(d)<={-1,0,1}:
        raise ValueError("invalid decisions")
    n = len(y)
    tn,fp,an,fn,tp,ap = (int(sum((y==i)&(d==j))) for i in (0,1) for j in (0,1,-1))
    pos,neg = tp+fn+ap,tn+fp+an
    k = n-ap-an
    result = dict(n=n,positive=pos,negative=neg,tp=tp,tn=tn,fp=fp,fn=fn,abstain=an+ap,
                  reject_pos=fraction(ap,pos),reject_neg=fraction(an,neg),accepted=k,
                  correct=tp+tn,errors=fp+fn,coverage=k/n,risk=fraction(fp+fn,k),
                  recall=fraction(tp,pos),recall_accepted=fraction(tp,tp+fn),
                  fpr=fraction(fp,neg),missed=fraction(fn+ap,pos),fnr=fraction(fn,pos),
                  accuracy=(tp+tn)/n,precision=fraction(tp,tp+fp) if pos else None,
                  specificity=fraction(tn,neg),fp1000=1000*fp/n,
                  f1=None,weighted=None,mcc=None,balanced=None,roc=None,ap=None,pr=None,brier=None)
    if neg and pos:
        prec,rec,_ = sk.precision_recall_curve(y,p)
        result.update(roc=float(sk.roc_auc_score(y,p)),ap=float(sk.average_precision_score(y,p)),
                      pr=float(sk.auc(rec,prec)))
        if k==n:
            result.update(f1=float(sk.f1_score(y,d,average="macro")),
                          weighted=float(sk.f1_score(y,d,average="weighted")),
                          balanced=float(sk.balanced_accuracy_score(y,d)),mcc=float(sk.matthews_corrcoef(y,d)))
        if prob:
            result.update(calibration(y,p))
    return result


def curve(error,score):
    """Ранг риска по возрастанию. Равные оценки образуют блок, внутри него
    ожидаемое число ошибок линейно по объёму. O(n log n), память O(n).
    При двух равных оценках и одной ошибке ожидаемый риск всегда 1/2.
    """
    error,score = arrays(error,score)
    order = np.argsort(score,kind="stable")
    stops = np.flatnonzero(np.r_[np.diff(score[order])!=0,True])+1
    counts = np.cumsum(error[order])[stops-1]
    risk = counts/stops
    n = len(error)
    at = np.interp(np.array(COVER)*n,np.r_[0,stops],np.r_[0,counts])/(np.array(COVER)*n)
    return dict(aurc=float(np.sum(risk*np.diff(np.r_[0,stops]))/n),
                rank_risk=at.tolist(),base=float(error.mean()),auroc=None,ap=None)


def error_metrics(error,score,prob=False):
    error,score = arrays(error,score)
    result = curve(error,score)
    if len(set(error))==2:
        result.update(auroc=float(sk.roc_auc_score(error,score)),ap=float(sk.average_precision_score(error,score)))
        if prob:
            result.update(calibration(error,score))
    return result


def cutoffs(error,score):
    error,score = arrays(error,score)
    limits = np.quantile(score,COVER,method="higher")
    order = np.argsort(score)
    stops = np.flatnonzero(np.r_[np.diff(score[order])!=0,True])+1
    safe = stops[np.cumsum(error[order])[stops-1]/stops<=.10]
    return dict(cuts=limits.tolist(),safe=float(score[order[safe[-1]-1]]) if len(safe) else None)


def operating(error,score,limits):
    error,score = arrays(error,score)
    out = []
    for cut in limits["cuts"]+[limits["safe"]]:
        take = score<=cut if cut is not None else np.zeros(len(score),bool)
        out.append([float(take.mean()),fraction(error[take].sum(),take.sum())])
    return out


def bounds(values,primary=False):
    x = np.asarray(values,float)
    x = x[np.isfinite(x)]
    if len(x)<100:
        return None
    a = .0125 if primary else .025
    return np.quantile(x,[a,1-a]).tolist()


def vector_f1(y,d):
    tp = np.sum((y==1)&(d==1),axis=-1)
    tn = np.sum((y==0)&(d==0),axis=-1)
    errors = np.sum(y!=d,axis=-1)
    return tp/(2*tp+errors)+tn/(2*tn+errors)


def bootstrap(y,groups,dec,scores,diag,latency):
    """Парные интервалы по целым кластерам, первая и вторая половины — домены."""
    y = np.asarray(y)
    groups = np.asarray(groups)
    index = np.array([np.flatnonzero(groups==g) for g in np.unique(groups)])
    rng = np.random.default_rng(812)
    n = len(index)//2
    if n!=24 or not all(len(set(y[ix]))==2 for ix in index):
        raise ValueError("unbalanced design")
    def draw(n):
        return rng.integers(0,n,(2000,n))
    ix = index[np.c_[draw(n),draw(n)+n]].reshape(2000,-1)
    ref = y[ix]
    d = {k:np.asarray(v)[ix] for k,v in dec.items()}
    def rate(k,cls):
        return np.mean(d[k][ref==cls].reshape(len(ix),-1),axis=1)
    def shift(k):
        mid = ix.shape[1]//2
        return vector_f1(ref[:,mid:],d[k][:,mid:])-vector_f1(ref[:,:mid],d[k][:,:mid])
    res = dict(G1=bounds(rate("D3",0)-rate("D6",0),True),
               recall=bounds(rate("D3",1)-rate("D6",1),True),G4=bounds(abs(shift("D3"))),
               G5=bounds(shift("D2")-shift("C5-R")),G11=bounds(vector_f1(ref,d["D4"])-vector_f1(ref,d["D2"])))
    err = d["D3"]!=ref
    conflict = d["D3"]!=d["D2"]
    with np.errstate(invalid="ignore",divide="ignore"):
        res["G8"] = bounds((err&conflict).sum(1)/conflict.sum(1)-(err&~conflict).sum(1)/(~conflict).sum(1))
    from scipy.stats import rankdata
    def roc(k):
        ranks = rankdata(np.asarray(scores[k])[ix],axis=1)
        m = err.sum(1)
        return ((ranks*err).sum(1)-m*(m+1)/2)/(m*(err.shape[1]-m))
    base = roc("R1")
    res.update(G6=bounds(roc("R12")-base),G7=bounds(roc("R13")-base))
    def risk(k):
        return np.array([curve(x,v)["rank_risk"][4] for x,v in zip(err,np.asarray(scores[k])[ix])])
    res["G9"] = bounds(risk("R1")-risk("meta"),True)
    res["G10"] = bounds(((d["P7"]==-1)&(d["D3"]==1)&(ref==1)).sum(1)/(ref==1).sum(1))
    res["extra_fp"] = bounds(rate("D3",0)-np.mean((d["P7"][ref==0]==1).reshape(len(ix),-1),axis=1))
    yy,dd = np.asarray(diag[0]),np.asarray(diag[1])
    ids = np.arange(len(yy)).reshape(-1,20)[draw(len(yy)//20)].reshape(len(ix),-1)
    res["G2"] = bounds(vector_f1(yy[ids],dd[ids]))
    return res
