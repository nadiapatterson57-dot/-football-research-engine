"""Offline exploratory model comparison. No network, booking, grading or writes.
Uses previously examined 2025/26 development dates ONLY. Not an independent test.
Requires existing backtest_poisson_v1.py, backtest_poisson_v2.py and production model.
"""
import sys
sys.dont_write_bytecode = True
import argparse
from collections import defaultdict, Counter
from datetime import date, timedelta
from itertools import groupby
from math import exp, log, isfinite
from pathlib import Path
import hashlib
import sqlite3
import backtest_poisson_v1 as v1
import backtest_poisson_v2 as v2

ROOT = Path(__file__).resolve().parent
START, SPLIT, END = date(2025,7,1), date(2026,1,1), date(2026,7,1)
NAMES = ('league','hybrid_v2','dc_fixed','elo_poisson','opponent_poisson','ensemble_fixed')
EXPECTED = {'model.py':'632bf349b7999049ddb6cb2b7f86309c823ba465595ec43c483691cbd36cfe89', 'fixture_identity.py':'b1cfcb5a3befd25102612674929765b4ae7566592926ac675161d500ba870fef', 'team_aliases.py':'b53b288f0696c7cd79cca6a197e770fa7e7ce7bbc2bd862082490c4484db9883'}

def clip(x, lo, hi): return min(hi,max(lo,x))
def rate(x): return clip(x,.05,5.)

def dc(lh,la,rho=-.08):
    # Fixed illustrative Dixon-Coles low-score dependence, NOT an optimized fit.
    lh,la=rate(lh),rate(la)
    h,a=v2.pmf(lh),v2.pmf(la)
    over=ph=pd=pa=0.
    for i,x in enumerate(h):
        for j,y in enumerate(a):
            factor = {(0,0):1-lh*la*rho,(0,1):1+lh*rho,(1,0):1+la*rho,(1,1):1-rho}.get((i,j),1.)
            p=x*y*factor
            if p<0: raise ValueError('Negative DC mass')
            if i+j>=2: over+=p
            if i>j: ph+=p
            elif i==j: pd+=p
            else: pa+=p
    z=ph+pd+pa
    return v2.assemble(over/z,ph/z,pd/z,pa/z)

class Dynamic:
    def __init__(self):
        self.elo=defaultdict(float); self.attack=defaultdict(float); self.defence=defaultdict(float)
        self.n=self.hg=self.ag=0
    def means(self):
        # Ten fixed pseudo-matches, venue mean prior 1.4/1.1.
        return (self.hg+14)/(self.n+10),(self.ag+11)/(self.n+10)
    def expected(self,h,a):
        d=clip(self.elo.get(h,0)-self.elo.get(a,0),-800,800)
        return 1/(1+10**(-(d+60)/400))
    def elo_rates(self,h,a):
        mh,ma=self.means()
        scale=10**(clip(self.elo.get(h,0)-self.elo.get(a,0),-400,400)/800)
        return rate(mh*scale),rate(ma/scale)
    def adjusted_rates(self,h,a):
        mh,ma=self.means()
        return rate(mh*exp(self.attack.get(h,0)+self.defence.get(a,0))),rate(ma*exp(self.attack.get(a,0)+self.defence.get(h,0)))
    def update_day(self,batch):
        # Accumulate gradients against the SAME pre-day state, then update.
        er=defaultdict(float); ar=defaultdict(float); dr=defaultdict(float); count=Counter()
        for _,_,h,a,hg,ag in batch:
            s=1. if hg>ag else .5 if hg==ag else 0.
            delta=20*(s-self.expected(h,a)); er[h]+=delta; er[a]-=delta
            lh,la=self.adjusted_rates(h,a)
            eh,ea=clip(hg-lh,-3,3),clip(ag-la,-3,3)
            ar[h]+=.035*eh; dr[a]+=.035*eh; ar[a]+=.035*ea; dr[h]+=.035*ea
            count[h]+=1;count[a]+=1
        for t,k in count.items():
            self.elo[t]=clip(self.elo.get(t,0)+er[t],-800,800)
            self.attack[t]=clip(.995**k*self.attack.get(t,0)+ar[t],-1.5,1.5)
            self.defence[t]=clip(.995**k*self.defence.get(t,0)+dr[t],-1.5,1.5)
        self.n+=len(batch); self.hg+=sum(r[4] for r in batch); self.ag+=sum(r[5] for r in batch)

def original_rates(hist,h,a,model):
    avg=hist.goals/(2*hist.played)
    hs,aws=hist.teams[h],hist.teams[a]
    return ((hs[1]/hs[0])/avg)*((aws[2]/aws[0])/avg)*avg*model.HOME_ADVANTAGE_MULT_HOME, ((aws[1]/aws[0])/avg)*((hs[2]/hs[0])/avg)*avg*model.HOME_ADVANTAGE_MULT_AWAY

def candidates(hist,dyn,h,a,model):
    p_b=hist.predict(h,a,model)
    if p_b is None:return None
    p,b=p_b
    hybrid=model._frozen_blend(p,b)
    d=dc(*original_rates(hist,h,a,model))
    e=v2.coherent(*dyn.elo_rates(h,a)); o=v2.coherent(*dyn.adjusted_rates(h,a))
    # Fixed equal weights; 1X2/DC coherence of ensemble is derived explicitly.
    z=[sum(q[i] for q in (hybrid,d,e,o))/4 for i in range(4)]
    ensemble=v2.assemble(*z)
    result=dict(zip(NAMES,(b,hybrid,d,e,o,ensemble)))
    for q in result.values():
        if any(not isfinite(x) or not 0<=x<=1 for x in q) or abs(sum(q[1:4])-1)>1e-9: raise ValueError('Invalid distribution')
    return result

def walk(rows,model):
    histories=defaultdict(model._HybridHistory); dynamics=defaultdict(Dynamic)
    ev={phase:{name:v1.Evaluation() for name in NAMES} for phase in ('early','late')}
    leagues={phase:defaultdict(lambda:{name:v1.Evaluation() for name in NAMES}) for phase in ev}
    last=None
    for day,items in groupby(rows,key=lambda r:r[0]):
        if last is not None and day<=last:raise ValueError('Unsorted history')
        last=day
        if day>=END:break
        batch=list(items)
        if day>=START:
            phase='early' if day<SPLIT else 'late'
            for _,comp,h,a,hg,ag in batch:
                es,ls=ev[phase],leagues[phase][comp]
                for n in NAMES: es[n].target+=1;ls[n].target+=1
                ps=candidates(histories[comp],dynamics[comp],h,a,model)
                if ps is None:continue
                y=v1.outcomes(hg,ag)
                for n,q in ps.items():es[n].add(q,ps['league'],y);ls[n].add(q,ps['league'],y)
        by_comp=defaultdict(list)
        for row in batch:
            _,comp,h,a,hg,ag=row
            histories[comp].add(h,a,hg,ag);by_comp[comp].append(row)
        for comp,group in by_comp.items():dynamics[comp].update_day(group)
    return ev,leagues

def ece(s):return sum(abs(p-y) for n,p,y in s.bins if n)/s.n

def report(ev,leagues):
    for phase,es in ev.items():
        ref=es['hybrid_v2'];n=ref.n
        if not n:raise RuntimeError('No eligible development data')
        assert all((e.n,e.target)==(n,ref.target) for e in es.values())
        print(f'\n{phase.upper()} | scored {n}/{ref.target}')
        print('MODEL                 O15 BRIER  O15 LOGLOSS  O15 ECE   1X2 BRIER  1X2 LOGLOSS  1X2 ACC')
        for name,e in es.items():
            s=e.model[0]
            print(f'{name:22} {s.brier():.6f}   {s.logloss():.6f}    {ece(s):.6f}  {e.multi_sq/n:.6f}   {e.multi_loss/n:.6f}     {e.multi_hits/n:.2%}')
    early,late=ev['early'],ev['late']
    print('\nEARLY-SELECTED EXPLORATORY CANDIDATES (NOT INDEPENDENT VALIDATION)')
    for market,metric in [('O15',lambda e:e.model[0].logloss()),('1X2',lambda e:e.multi_loss/e.n)]:
        chosen=min(NAMES,key=lambda n:metric(early[n]))
        print(f'{market}: {chosen} | late loss {metric(late[chosen]):.6f} vs hybrid {metric(late["hybrid_v2"]):.6f}')
        for comp,es in sorted(leagues['late'].items()):
            n=es['hybrid_v2'].n
            if n: print(f'  {comp:28} N={n:4} chosen={metric(es[chosen]):.6f} hybrid={metric(es["hybrid_v2"]):.6f}')
    print('\nNo automatic promotion. Neither development segment is pristine; no new 2026/27 data scored.')

def tests(model):
    for h,a in ((.05,.05),(1.5,1.2),(5.,5.)):
        p=dc(h,a); q=dc(a,h)
        assert abs(sum(p[1:4])-1)<1e-10 and abs(p[1]-q[3])<1e-10
        assert abs(p[4]-(1-p[3]))<1e-10
    d=Dynamic(); base=d.elo_rates('A','B'); adjusted=d.adjusted_rates('A','B')
    d.update_day([(START,'T','A','B',4,0)])
    assert d.elo['A']>0>d.elo['B'] and d.elo_rates('A','B')[0]>base[0] and d.adjusted_rates('A','B')[0]>adjusted[0]
    rows=[(START-timedelta(days=i),'T','A','B',2,1) for i in range(5,0,-1)]
    rows += [(START,'T','A','B',4,0),(START,'T','B','A',0,1),(SPLIT,'T','A','B',2,2)]
    ev,_=walk(rows,model)
    other,_=walk(rows[:5]+[(START,'T','A','B',0,0),(START,'T','B','A',4,3),rows[-1],(END,'T','A','B',10,0)],model)
    assert all(e.n==2 and e.target==2 for e in ev['early'].values())
    for n in NAMES:
        assert [s.sum_p for s in ev['early'][n].model]==[s.sum_p for s in other['early'][n].model]
    assert all(e.n==1 for e in other['late'].values())
    print('Research tests passed: DC normalization/symmetry, dynamic updates, equal samples, same-day isolation, future cutoff.')

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--self-test',action='store_true');args=ap.parse_args()
    from src import model
    from src.fixture_identity import COUNTRY_LEAGUES,canonical_history_team
    if model.MODEL_VERSION!='hybrid_v2':raise RuntimeError('Unexpected production model')
    for name,want in EXPECTED.items():
        got=hashlib.sha256((ROOT/'src'/name).read_bytes()).hexdigest()
        if got!=want:raise RuntimeError(f'Source fingerprint changed: {name}; stop for review')
    tests(model)
    if args.self_test:return
    supported={x for m in COUNTRY_LEAGUES.values() for x in m.values()}
    with __import__('contextlib').closing(sqlite3.connect((ROOT/'data'/'real_football.db').resolve().as_uri()+'?mode=ro',uri=True)) as con:
        con.execute('PRAGMA query_only=ON');con.execute('BEGIN')
        rows,audit=model._load_prior_rows(con,canonical_history_team,supported,END)
    print('EXPLORATORY RESEARCH | previously examined 2025/26 development data only')
    print('Window:',START,'to',END,'exclusive | split:',SPLIT,'| prior-day history only')
    print('Rows loaded:',len(rows),'| history audit:',dict(audit))
    for f in (Path(__file__),Path(v1.__file__),Path(v2.__file__),Path(model.__file__)):
        print('SHA256',f.name,hashlib.sha256(f.read_bytes()).hexdigest())
    ev,leagues=walk(rows,model)
    es=[ev[p]['hybrid_v2'] for p in ('early','late')]
    n=sum(e.n for e in es); targets=sum(e.target for e in es)
    multi=sum(e.multi_loss for e in es)/n if n else float('nan')
    if (targets,n)!=(7106,6737) or abs(multi-1.02667)>0.0000051:
        raise RuntimeError(f'Frozen baseline drift: targets={targets} scored={n} 1X2 logloss={multi}; inspect before comparing')
    print('Known development 1X2 baseline reproduced:',targets,n, f'{multi:.6f}')
    report(ev,leagues)
    print('READ ONLY. No odds, booking, model changes, profit simulation or claims of live performance.')

if __name__=='__main__':main()
