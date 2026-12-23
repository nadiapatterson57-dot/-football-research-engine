"""Read-only fixed challenger check. No network, grading, booking or production edits.
Development-selected challenger: unchanged Hybrid V2 Over 1.5, fixed research ensemble 1X2.
Evaluation window fixed to 2026-12-10 through 2026-12-14 inclusive; retrospective only.
"""
import sys
sys.dont_write_bytecode = True
import argparse
from collections import defaultdict, Counter
from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
from itertools import groupby
from math import log
from pathlib import Path
import sqlite3
import research_models_v3 as research
import backtest_poisson_v1 as v1
import backtest_poisson_v2 as v2

ROOT = Path(__file__).resolve().parent
START, END = date(2026,12,10), date(2026,12,15)
HASHES = {
    'research_models_v3.py':'09ff6a6d10614697115ffdff217194a5f650b13e7c94486f1a199b70032aec87',
    'backtest_poisson_v1.py':'9b7d35c2bc94a89ea22fc912211a7c341b7444bb40a63aa88b14003f5fd1b105',
    'backtest_poisson_v2.py':'45c77e127cd91e3283ea16b159b453452aabcfa720077423514cf98a6f6d9962',
    **{'src/'+name: h for name,h in research.EXPECTED.items()},
}

def predict(hist, dynamic, h, a, model):
    ps=research.candidates(hist,dynamic,h,a,model)
    if ps is None: return None
    base=ps['hybrid_v2']; ens=ps['ensemble_fixed']
    candidate=v2.assemble(base[0], *ens[1:4])
    assert candidate[0]==base[0]
    return base,candidate,ps['league']

def walk(rows,model):
    histories=defaultdict(model._HybridHistory); dynamics=defaultdict(research.Dynamic)
    scores={name:v1.Evaluation() for name in ('hybrid_v2','challenger')}
    observations=[]; counts=Counter(); last=None
    for day,items in groupby(rows,key=lambda r:r[0]):
        if last is not None and day<=last: raise ValueError('Unsorted history')
        last=day
        if day>=END:break
        batch=list(items)
        if day>=START:
            for _,comp,h,a,hg,ag in batch:
                counts[day]+=1
                for score in scores.values():score.target+=1
                prediction=predict(histories[comp],dynamics[comp],h,a,model)
                if prediction is None:continue
                p,q,b=prediction; y=v1.outcomes(hg,ag)
                scores['hybrid_v2'].add(p,b,y);scores['challenger'].add(q,b,y)
                k=y[1:4].index(1)
                # Signed paired differences: negative = challenger better.
                loss=log(max(v1.EPS,p[k+1]))-log(max(v1.EPS,q[k+1]))
                brier=sum((q[i]-y[i])**2-(p[i]-y[i])**2 for i in (1,2,3))
                observations.append((day,comp,h,a,p,q,loss,brier))
        groups=defaultdict(list)
        for r in batch:
            _,comp,h,a,hg,ag=r
            histories[comp].add(h,a,hg,ag); groups[comp].append(r)
        for comp,group in groups.items():dynamics[comp].update_day(group)
    return scores,observations,counts

def tests(model):
    # Altering today's outcomes changes scores but not today's predictions.
    train=[(START-timedelta(days=i),'T','A','B',2,1) for i in range(6,0,-1)]
    day=[(START,'T','A','B',3,0),(START,'T','B','A',1,0)]
    future=[(END,'T','A','B',8,0)]
    a,obs,counts=walk(train+day+future,model)
    b,other,_=walk(train+[(START,'T','A','B',0,3),(START,'T','B','A',0,4)],model)
    assert len(obs)==len(other)==2 and sum(counts.values())==2
    assert [r[:6] for r in obs]==[r[:6] for r in other]
    assert all(r[4][0]==r[5][0] for r in obs)
    assert all(e.n==e.target==2 for e in a.values())
    assert a['hybrid_v2'].model[0].sq==a['challenger'].model[0].sq
    assert a['hybrid_v2'].model[0].loss==a['challenger'].model[0].loss
    assert abs(sum(r[6] for r in obs)-(a['challenger'].multi_loss-a['hybrid_v2'].multi_loss))<1e-10
    assert abs(sum(r[7] for r in obs)-(a['challenger'].multi_sq-a['hybrid_v2'].multi_sq))<1e-10
    print('Challenger tests passed: fixed O15 parity, identical samples, same-day isolation, cutoff, paired loss calculations.')

def report(scores,obs,counts):
    ref=scores['hybrid_v2'];n=ref.n
    if not n:raise RuntimeError('No eligible matches in fixed test window')
    if any((s.n,s.target)!=(n,ref.target) for s in scores.values()):raise RuntimeError('Sample mismatch')
    print(f'Targets: {ref.target} | scored: {n} | skipped: {ref.target-n} | coverage: {n/ref.target:.2%}')
    print('MODEL             O15 BRIER   O15 LOSS    O15 ECE     1X2 BRIER   1X2 LOSS    1X2 ACC')
    for name,s in scores.items():
        o=s.model[0]
        print(f'{name:18} {o.brier():.6f}    {o.logloss():.6f}    {research.ece(o):.6f}    {s.multi_sq/n:.6f}    {s.multi_loss/n:.6f}    {s.multi_hits/n:.2%}')
    print('Paired challenger minus Hybrid V2 (negative = improvement):')
    print(f'1X2 log loss: {sum(r[6] for r in obs)/n:+.6f} | Brier: {sum(r[7] for r in obs)/n:+.6f}')
    for col,title in ((0,'By date'),(1,'By competition')):
        print(title+' (descriptive, small groups):')
        groups=defaultdict(list)
        for r in obs:groups[r[col]].append(r)
        keys=sorted(counts) if col==0 else sorted(groups)
        for key in keys:
            g=groups[key]
            if not g: print(f'  {key}: no eligible matches');continue
            label=f'{len(g)}/{counts[key]}' if col==0 else str(len(g))
            print(f'  {str(key):26} N={label:>7} logloss diff={sum(r[6] for r in g)/len(g):+.6f} Brier diff={sum(r[7] for r in g)/len(g):+.6f}')
    print('Small retrospective temporal check, not a pristine or prospective holdout. No promotion decision, retuning, or profit claims.')

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--self-test',action='store_true');args=ap.parse_args()
    for path,expected in HASHES.items():
        actual=sha256((ROOT/path).read_bytes()).hexdigest()
        if actual!=expected:raise RuntimeError(f'Frozen dependency changed: {path}')
    from src import model
    from src.fixture_identity import COUNTRY_LEAGUES,canonical_history_team
    if model.MODEL_VERSION!='hybrid_v2':raise RuntimeError('Unexpected production model')
    tests(model)
    if args.self_test:return
    supported={x for m in COUNTRY_LEAGUES.values() for x in m.values()}
    uri=(ROOT/'data'/'real_football.db').resolve().as_uri()+'?mode=ro'
    with closing(sqlite3.connect(uri,uri=True)) as con:
        con.execute('PRAGMA query_only=ON');con.execute('BEGIN')
        rows,audit=model._load_prior_rows(con,canonical_history_team,supported,END)
    print('FIXED CHALLENGER | Dec 10-14, 2026 | prior-day history only')
    print('Rows loaded:',len(rows),'| history audit:',dict(audit))
    print('History SHA256:',sha256(repr(rows).encode('utf-8')).hexdigest())
    print('Frozen research SHA256:',HASHES['research_models_v3.py'])
    print('Script SHA256:',sha256(Path(__file__).read_bytes()).hexdigest())
    report(*walk(rows,model))
    print('READ ONLY. No prediction records or production files modified.')

if __name__=='__main__':main()
