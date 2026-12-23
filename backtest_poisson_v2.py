"""Offline V2 candidate comparison. Requires unchanged backtest_poisson_v1.py.
Read-only development data; no live requests, source edits, booking or grading.
"""
import sys
sys.dont_write_bytecode = True
import argparse
from collections import defaultdict
from datetime import date
from itertools import groupby
from math import exp, isfinite, log
import sqlite3
import backtest_poisson_v1 as v1

SPLIT = date(2026, 1, 1)
PRIOR = 8.0  # prior effective matches; fixed before evaluation
HALVES = (None, 90, 180, 365)
NAMES = ('league', 'v1', 'coherent_v1', 'blend_v1_league', 'venue_all', 'venue_90', 'venue_180', 'venue_365')


def pmf(lam):
    if not isfinite(lam) or lam < 0 or lam > 100:
        raise ValueError(f'Invalid or unsupported goal rate: {lam}')
    p = exp(-lam)
    out = [p]
    for k in range(1, 512):
        p *= lam / k
        out.append(p)
        if k > lam and p < 1e-15 and sum(out) >= 1-1e-12:
            break
    else:
        raise ValueError('Poisson tail did not converge')
    total = sum(out)
    return [x/total for x in out]


def coherent(lh, la):
    h, a = pmf(lh), pmf(la)
    ph = pd = pa = 0.0
    for i, x in enumerate(h):
        for j, y in enumerate(a):
            p = x*y
            if i>j: ph += p
            elif i==j: pd += p
            else: pa += p
    z = ph+pd+pa
    ph,pd,pa = ph/z,pd/z,pa/z
    po = 1-exp(-(lh+la))*(1+lh+la)
    return assemble(po,ph,pd,pa)


def assemble(po,ph,pd,pa):
    clip=lambda x: min(1.,max(0.,x))
    p=tuple(clip(x) for x in (po,ph,pd,pa,ph+pd,pa+pd))
    if abs(sum(p[1:4])-1)>1e-10 or any(not isfinite(x) for x in p):
        raise AssertionError(f'Incoherent distribution: {p}')
    return p


class Venue:
    def __init__(self, half):
        self.half=half
        self.day=None
        self.league=[0.,0.,0.]  # matches, home goals, away goals
        self.teams=defaultdict(lambda: [[0.,0.,0.],[0.,0.,0.]])

    def advance(self, day):
        if self.day is not None:
            delta=(day-self.day).days
            if delta<0: raise ValueError('Unsorted dates')
            w=0.5**(delta/self.half) if self.half else 1.
            if w!=1:
                self.league=[x*w for x in self.league]
                for sides in self.teams.values():
                    for s in sides:
                        for i in range(3): s[i]*=w
        self.day=day

    def add(self,h,a,hg,ag):
        for s,gf,ga in ((self.league,hg,ag),(self.teams[h][0],hg,ag),(self.teams[a][1],ag,hg)):
            s[0]+=1; s[1]+=gf; s[2]+=ga

    def predict(self,h,a):
        n,hg,ag=self.league
        # Slight fixed smoothing makes zero-goal synthetic leagues well-defined.
        mh=(hg+1)/(n+1); ma=(ag+1)/(n+1)
        hs=self.teams.get(h,[[0.,0.,0.],[0.,0.,0.]])[0]
        aws=self.teams.get(a,[[0.,0.,0.],[0.,0.,0.]])[1]
        rate=lambda s,i,prior: (s[i]+PRIOR*prior)/(s[0]+PRIOR)
        lh=rate(hs,1,mh)*rate(aws,2,mh)/mh
        la=rate(aws,1,ma)*rate(hs,2,ma)/ma
        return coherent(lh,la)


def candidates(hist,venues,h,a,model):
    pred=hist.predict(h,a,model)
    if pred is None: return None
    p,b=pred
    avg=hist.goals/(2*hist.played)
    hs,aws=hist.teams[h],hist.teams[a]
    ha,hd=(hs[1]/hs[0])/avg,(hs[2]/hs[0])/avg
    aa,ad=(aws[1]/aws[0])/avg,(aws[2]/aws[0])/avg
    lh=ha*ad*avg*model.HOME_ADVANTAGE_MULT_HOME
    la=aa*hd*avg*model.HOME_ADVANTAGE_MULT_AWAY
    blend=[(p[i]+b[i])/2 for i in range(4)]
    return dict(zip(NAMES,[b,p,coherent(lh,la),assemble(*blend),*(v.predict(h,a) for v in venues)]))


def walk(rows,model):
    hist=defaultdict(v1.History)
    venues=defaultdict(lambda:[Venue(h) for h in HALVES])
    evaluations={phase:{name:v1.Evaluation() for name in NAMES} for phase in ('early','late')}
    league_evals={phase:defaultdict(lambda:{name:v1.Evaluation() for name in NAMES}) for phase in ('early','late')}
    total=0
    for day, batch in groupby(rows,key=lambda r:r[0]):
        if day>=v1.END: break
        batch=list(batch)
        for comp in {r[1] for r in batch}:
            for venue in venues[comp]: venue.advance(day)
        if day>=v1.START:
            phase='early' if day<SPLIT else 'late'
            for _,comp,h,a,hg,ag in batch:
                total+=1
                ev=evaluations[phase]; le=league_evals[phase][comp]
                for name in NAMES: ev[name].target+=1; le[name].target+=1
                preds=candidates(hist[comp],venues[comp],h,a,model)
                if preds is None: continue
                y=v1.outcomes(hg,ag)
                for name,p in preds.items():
                    ev[name].add(p,preds['league'],y)
                    le[name].add(p,preds['league'],y)
        # All same-day predictions precede ALL score updates.
        for _,comp,h,a,hg,ag in batch:
            hist[comp].add(h,a,hg,ag)
            for venue in venues[comp]: venue.add(h,a,hg,ag)
    return evaluations,league_evals,total


def tests(model):
    v1.tests(model)
    for lh,la in ((0,0),(0,3),(1.5,1.2),(8,12),(20,20)):
        p=coherent(lh,la)
        assert abs(sum(p[1:4])-1)<1e-12
        assert abs(p[4]-(1-p[3]))<1e-12 and abs(p[5]-(1-p[1]))<1e-12
        q=coherent(la,lh)
        assert abs(p[1]-q[3])<1e-12
    assert coherent(0,0)==(0.,0.,1.,0.,1.,1.)
    venue=Venue(90); venue.advance(date(2025,1,1)); venue.add('A','B',2,1); venue.advance(date(2025,4,1))
    assert venue.league==[.5,1.,.5]
    rows=[(date(2025,6,29),'Test','A','B',2,1)]*4
    rows += [(v1.START,'Test','A','B',3,0),(v1.START,'Test','B','A',1,2),(date(2025,7,2),'Test','A','B',1,1),(v1.END,'Test','A','B',99,99)]
    ev,_,n=walk(rows,model)
    assert n==3 and all(e.n==1 and e.target==3 for e in ev['early'].values())
    changed=rows[:-2]+[(date(2025,7,2),'Test','A','B',0,0),(v1.END,'Test','A','B',0,0)]
    other,_,_=walk(changed,model)
    for name in NAMES:
        assert all(abs(x.sum_p-y.sum_p)<1e-12 for x,y in zip(ev['early'][name].model,other['early'][name].model))
    print('V2 synthetic tests passed: coherent probabilities, decay, shared evidence gate, same-day isolation, target independence and holdout isolation.')


def ece(s):
    return sum(abs(sp-sy) for n,sp,sy in s.bins if n)/s.n


def report(evals,leagues):
    early,late=evals['early'],evals['late']
    if not early['v1'].n or not late['v1'].n: raise ValueError('Both development segments require scored matches')
    print(f'Fixed venue prior: {PRIOR} effective matches; half-lives: {HALVES}')
    print('Selection criterion: lowest early log loss, separately for Over 1.5 and 1X2.')
    for phase,es in evals.items():
        print(f'\n{phase.upper()} | scored {es["v1"].n}/{es["v1"].target}')
        print('MODEL                 O15 BRIER  O15 LOGLOSS  O15 ECE  1X2 BRIER  1X2 LOGLOSS  1X2 ACC')
        for name,e in es.items():
            assert e.n==es['v1'].n and e.target==es['v1'].target
            print(f'{name:22} {e.model[0].brier():.5f}     {e.model[0].logloss():.5f}     {ece(e.model[0]):.5f}  {e.multi_sq/e.n:.5f}    {e.multi_loss/e.n:.5f}     {e.multi_hits/e.n:.2%}')
    chosen_o=min(NAMES,key=lambda name:early[name].model[0].logloss())
    chosen_x=min(NAMES,key=lambda name:early[name].multi_loss/early[name].n)
    print('\nEARLY-SELECTED MODELS (no automatic promotion):')
    for market,name,metric in [('Over 1.5',chosen_o,lambda e:e.model[0].logloss()),('1X2',chosen_x,lambda e:e.multi_loss/e.n)]:
        print(f'{market}: {name} | late log loss {metric(late[name]):.5f} | V1 {metric(late["v1"]):.5f} | league {metric(late["league"]):.5f}')
    print('\nLATE LEAGUE | N | O15 SELECTED/V1/LEAGUE LOGLOSS | 1X2 SELECTED/V1/LEAGUE LOGLOSS')
    for comp,es in sorted(leagues['late'].items()):
        n=es['v1'].n
        if not n: continue
        o='/'.join(f'{es[k].model[0].logloss():.5f}' for k in (chosen_o,'v1','league'))
        x='/'.join(f'{es[k].multi_loss/n:.5f}' for k in (chosen_x,'v1','league'))
        print(f'{comp:30} {n:5} {o} {x}')
    print('\nLATE OVER15 CALIBRATION | N | MEAN P | ACTUAL RATE')
    for name in dict.fromkeys(('v1',chosen_o)):
        for i,(n,sp,sy) in enumerate(late[name].model[0].bins):
            if n: print(f'{name:22} {i/10:.1f}-{(i+1)/10:.1f} {n:5} {sp/n:.2%} {sy/n:.2%}')


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--self-test',action='store_true')
    args=ap.parse_args()
    from src import model
    from src.fixture_identity import COUNTRY_LEAGUES,canonical_history_team
    expected=(5,8,1.18,.95,.01,.95)
    observed=tuple(getattr(model,k,None) for k in ('MIN_HISTORY_MATCHES','MAX_GOALS','HOME_ADVANTAGE_MULT_HOME','HOME_ADVANTAGE_MULT_AWAY','PROB_FLOOR','PROB_CAP'))
    if observed!=expected: raise RuntimeError(f'Unexpected V1 model constants: {observed}')
    tests(model)
    if args.self_test:return
    supported={league for mapping in COUNTRY_LEAGUES.values() for league in mapping.values()}
    db=v1.ROOT/'data'/'real_football.db'
    with sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True) as con:
        con.execute('PRAGMA query_only=ON'); con.execute('BEGIN')
        count=con.execute('SELECT COUNT(*) FROM team_matches').fetchone()[0]
        holdout=con.execute('SELECT COUNT(*) FROM team_matches WHERE substr(kickoff_utc,1,10)>=?',(v1.END.isoformat(),)).fetchone()[0]
        rows,audit=v1.load_rows(con,canonical_history_team,supported)
    con.close()
    print(f'Historical rows: {count} | Reserved holdout rows: {holdout} | Usable pre-holdout rows: {len(rows)}')
    print('History audit:',dict(audit))
    print(f'Early development: {v1.START} to {SPLIT} (exclusive); late development: {SPLIT} to {v1.END} (exclusive)')
    ev,leagues,total=walk(rows,model)
    print('Development targets:',total,'| common scored:',sum(e['v1'].n for e in ev.values()))
    report(ev,leagues)
    print('\nREAD ONLY. Holdout scores not loaded. No live changes. Both segments are development data; no historical odds or profit simulation.')

if __name__=='__main__':main()
