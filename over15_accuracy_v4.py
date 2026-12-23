"""Original Football Research engine: read-only V4 challenger backtest.
Uses existing V2 history/identity rules; no booking, promotion, or DB writes.
Python 3.12, no additional pip packages.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
from itertools import groupby
from math import sqrt
from pathlib import Path
import over15_intelligence_v2 as v

ROOT = Path(__file__).resolve().parent
LATER = date(2026, 12, 20)
NAMES = ("Hybrid V2", "Consensus V3", "Low-score V4")
BANDS = (.75, .80, .85, .90)

def features(f):
    # Only existing prior-day team features. No historical odds assumed.
    return (v.logit(f["legacy"]), v.logit(f["raw"]), v.logit(f["league"]),
            f["lh"]+f["la"], abs(f["lh"]-f["la"]), sum(f["low"]),
            (f["h_under"]+f["a_under"])/2, max(f["h_under"],f["a_under"]),
            (f["h_zero"]+f["a_zero"])/2, max(f["h_zero"],f["a_zero"]),
            (f["h_cs"]+f["a_cs"])/2, max(f["h_cs"],f["a_cs"]),
            f["h_zero"]*f["a_cs"]+f["a_zero"]*f["h_cs"])

def fit(train):
    if len(train)<500 or min(sum(y for _,y in train),sum(1-y for _,y in train))<75:
        return None
    xs=[features(f) for f,_ in train]
    n=len(xs); d=len(xs[0])
    means=[sum(x[j] for x in xs)/n for j in range(d)]
    scales=[max(.05,sqrt(sum((x[j]-means[j])**2 for x in xs)/n)) for j in range(d)]
    # Ridge logistic residual around original Hybrid probability.
    zs=[(1.,)+tuple((x[j]-means[j])/scales[j] for j in range(d)) for x in xs]
    offsets=[v.logit(f["legacy"]) for f,_ in train]
    ys=[y for _,y in train]
    w=[0.]*(d+1)
    for _ in range(220):
        g=[0.]+[.08*x for x in w[1:]]
        for z,o,y in zip(zs,offsets,ys):
            err=v.logistic(o+sum(a*b for a,b in zip(w,z)))-y
            for j,x in enumerate(z): g[j]+=err*x/n
        w=[a-.12*b for a,b in zip(w,g)]
    return means,scales,w

def predict(f,model):
    means,scales,w=model
    x=features(f)
    z=(1.,)+tuple((a-b)/c for a,b,c in zip(x,means,scales))
    return v.clip(v.logistic(v.logit(f["legacy"])+sum(a*b for a,b in zip(w,z))))

def walk(rows,model):
    histories=defaultdict(lambda:v.History(model))
    train=[]; test=[]; counts=Counter()
    for day,batch in groupby(rows,key=lambda x:x[0]):
        batch=list(batch)
        if day>=v.TRAIN_START:
            phase="train" if day<v.EVAL_START else "eval"
            for _,c,h,a,hg,ag in batch:
                counts[phase+" total"]+=1
                f=histories[c].features(day,h,a)
                if f is None: continue
                counts[phase+" eligible"]+=1
                y=int(hg+ag>=2)
                if phase=="train":train.append((f,y))
                else:test.append((day,c,h,a,hg,ag,f))
        # All results on the same day withheld until all predictions are made.
        for _,c,h,a,hg,ag in batch:histories[c].add(day,h,a,hg,ag)
    return train,test,counts

def evaluate(test,coef,model):
    out=[]
    for day,c,h,a,hg,ag,f in test:
        cal=v.calibrated(f["raw"],coef)
        out.append((day,c,h,a,hg,ag,(f["legacy"],(f["legacy"]+cal)/2,predict(f,model))))
    return out

def report(title,rows,detail=True):
    print("\n"+title,"| common eligible:",len(rows))
    if not rows: print("No eligible matches in this period.");return
    print("Model | N | Actual O1.5 | Mean P | Brier | Log loss")
    for i,name in enumerate(NAMES):
        n,actual,p,brier,loss=v.metrics([(r[6][i],int(r[4]+r[5]>=2)) for r in rows])
        print(f"{name:15s} | {n} | {actual:.2%} | {p:.2%} | {brier:.6f} | {loss:.6f}")
    if not detail:return
    print("Model | Cutoff | N | Observed O1.5 | 0-0 | 1-0 | 0-1")
    for i,name in enumerate(NAMES):
        for t in BANDS:
            selected=[r for r in rows if r[6][i]>=t]
            bad=Counter((r[4],r[5]) for r in selected if r[4]+r[5]<2)
            hit=f"{1-sum(bad.values())/len(selected):.2%}" if selected else "N/A"
            print(f"{name:15s} | {t:.0%} | {len(selected)} | {hit} | {bad[0,0]} | {bad[1,0]} | {bad[0,1]}")
    # Equal coverage: compare ranking quality rather than increasing the cutoff.
    n=len(rows)//4
    if n:
        print(f"Equal coverage comparison: top {n} by model estimate (retrospective)")
        for i,name in enumerate(NAMES):
            top=sorted(rows,key=lambda r:(-r[6][i],r[0],r[1],r[2],r[3]))[:n]
            low=sum(r[4]+r[5]<2 for r in top)
            print(f"{name:15s} | low-score failures {low}/{n} | O1.5 observed {1-low/n:.2%}")

def backtest():
    now=datetime.now(v.UTC); db=ROOT/"data"/"real_football.db"
    if not db.is_file():raise SystemExit("Run from the original project; data/real_football.db not found.")
    m,rows,audit=v.load(db,now)
    rows=sorted(rows,key=lambda r:r[0])
    if not rows:raise SystemExit("No eligible historical records.")
    train,test,counts=walk(rows,m)
    print("OVER 1.5 V4 | read-only challenger | no production changes")
    print("Source history:",len(rows),"| range:",rows[0][0],"to",rows[-1][0],"| audit:",dict(audit))
    print("Counts:",dict(counts))
    coef=v.fit([(f["raw"],y) for f,y in train])
    challenger=fit(train)
    if coef is None or challenger is None:raise SystemExit("Insufficient training data; no fit.")
    ev=evaluate(test,coef,challenger)
    old=[r for r in ev if r[0]<LATER]; recent=[r for r in ev if r[0]>=LATER]
    report("Previously examined evaluation window (not independent)",old)
    report("Later date window: 20 Dec 2026 onward (not certified unseen)",recent)
    print("\nCompetition level (previously examined sample):")
    for l in sorted({r[1] for r in old}):report(l,[r for r in old if r[1]==l],False)
    print("\nHistorical results only. No verified historical odds comparison or profitability claim.")
    print("Later sample may be small or absent; no automatic promotion. Prospectively grade frozen forecasts before adoption.")

def selftest():
    import random
    rng=random.Random(8)
    def f(x):
        return dict(legacy=.75,raw=.75,league=.75,lh=1.3,la=1.2,low=(.08,.09,.08),
                    h_under=x,a_under=x,h_zero=x,a_zero=x,h_cs=x,a_cs=x)
    train=[(f(x),int(rng.random()<(.95-.6*x))) for x in (rng.random() for _ in range(650))]
    model=fit(train);assert model is not None
    assert predict(f(.1),model)>predict(f(.9),model)
    assert 0<predict(f(.1),model)<1
    assert fit(train[:10]) is None
    # Test same-day exclusion and fitting period separation using a fake history.
    from unittest.mock import patch
    class H:
        def __init__(self,m):self.days=[]
        def features(self,day,h,a):
            assert all(d<day for d in self.days)
            return f(.2)
        def add(self,day,*args):self.days.append(day)
    rows=[(date(2025,7,2),"L","A","B",1,0),(date(2025,7,2),"L","C","D",2,1),
          (date(2026,7,2),"L","A","B",1,1)]
    with patch.object(v,"History",H):
        tr,te,_=walk(rows,None)
    assert len(tr)==2 and len(te)==1 and sum(y for _,y in tr)==1
    assert len(evaluate(te,(0.,1.),model))==1
    print("PASS: residual model, low-score feature response, insufficient data gate, same-day isolation and frozen split (synthetic tests).")

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--self-test",action="store_true");g.add_argument("--backtest",action="store_true")
    a=p.parse_args()
    if a.self_test:selftest()
    else:backtest()
