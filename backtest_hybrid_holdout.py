"""Frozen hybrid evaluation on 2026/27 holdout. Read-only, no live requests.
Requires existing backtest_poisson_v1.py and unchanged installed V1 model.
No tuning or automatic promotion. Run --self-test before --evaluate.
"""
import sys
sys.dont_write_bytecode = True
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
from itertools import groupby
from math import isfinite
from pathlib import Path
import hashlib
import sqlite3
import backtest_poisson_v1 as v1

ROOT = Path(__file__).resolve().parent
START = date(2026, 7, 1)
END = date(2026, 12, 14)  # exclude current day and all later dates
EXPECTED = (5, 8, 1.18, .95, .01, .95)
NAMES = ('v1', 'league', 'hybrid')


def hybrid(p, b):
    # Identical Over 1.5 blend to the development candidate. All remaining
    # probabilities, including existing DC clamps, are unchanged V1.
    return ((p[0]+b[0])/2, *p[1:])


def load(con, canonical, supported):
    # Reuse exactly the earlier audited history loader with a bounded end date.
    # Only change its module cutoff temporarily, never the on-disk source.
    old = v1.END
    try:
        v1.END = END
        return v1.load_rows(con, canonical, supported)
    finally:
        v1.END = old


def walk(rows, model, start=START, end=END):
    histories = defaultdict(v1.History)
    ev = {n:v1.Evaluation() for n in NAMES}
    leagues = defaultdict(lambda: {n:v1.Evaluation() for n in NAMES})
    previous = None
    for day, items in groupby(rows, key=lambda r:r[0]):
        if previous is not None and day < previous:
            raise ValueError('Unsorted history')
        previous = day
        if day >= end:
            break
        batch = list(items)
        if day >= start:
            for _, comp, h, a, hg, ag in batch:
                le = leagues[comp]
                for name in NAMES:
                    ev[name].target += 1
                    le[name].target += 1
                pred = histories[comp].predict(h,a,model)
                if pred is None:
                    continue
                p,b = pred
                y = v1.outcomes(hg,ag)
                for name,q in (('v1',p),('league',b),('hybrid',hybrid(p,b))):
                    ev[name].add(q,b,y)
                    le[name].add(q,b,y)
        for _,comp,h,a,hg,ag in batch:
            histories[comp].add(h,a,hg,ag)
    return ev, leagues


def ece(s):
    return sum(abs(sp-sy) for n,sp,sy in s.bins if n)/s.n


def check_equal(ev):
    base = ev['v1']
    assert all((e.n,e.target)==(base.n,base.target) for e in ev.values())
    h = ev['hybrid']
    for k in ('multi_sq','multi_loss','multi_hits'):
        assert getattr(h,k)==getattr(base,k)
    for i in range(1,6):
        assert vars(h.model[i])==vars(base.model[i])


def tests(model):
    v1.tests(model)
    train=[(date(2026,6,30),'Test','A','B',2,1)]*4
    first=[(START,'Test','A','B',3,0),(START,'Test','B','A',1,2)]
    next_day=date(2026,7,2)
    rows=train+first+[(next_day,'Test','A','B',2,2),(END,'Test','A','B',99,99)]
    ev,_=walk(rows,model)
    assert ev['v1'].target==3 and ev['v1'].n==1
    check_equal(ev)
    assert abs(ev['hybrid'].model[0].sum_p-(ev['v1'].model[0].sum_p+ev['league'].model[0].sum_p)/2)<1e-12
    changed=rows[:-2]+[(next_day,'Test','A','B',0,0),(END,'Test','A','B',0,0)]
    other,_=walk(changed,model)
    assert all([s.sum_p for s in ev[k].model]==[s.sum_p for s in other[k].model] for k in NAMES)
    con=sqlite3.connect(':memory:')
    con.execute('CREATE TABLE team_matches(event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc)')
    con.executemany('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?)',[(str(i),'Test','A','B',2,1,d.isoformat()) for i,d in enumerate((date(2026,6,30),START,END))])
    original=v1.END
    loaded,audit=load(con,lambda comp,name:name,{'Test'})
    assert len(loaded)==2 and not audit and v1.END==original
    con.close()
    print('Hybrid synthetic tests passed: frozen blend, unchanged V1 1X2/DC, equal samples, same-day isolation, target independence, end cutoff.')


def report(ev, leagues):
    check_equal(ev)
    n=ev['v1'].n
    target=ev['v1'].target
    if not n:
        raise RuntimeError('No eligible holdout matches; no conclusion.')
    print(f'Holdout targets: {target} | Scored: {n} | Skipped: {target-n} | Coverage: {n/target:.2%}')
    print('\nMODEL | O15 BRIER | O15 LOGLOSS | O15 ECE | 1X2 BRIER | 1X2 LOGLOSS | 1X2 ACC')
    for name,e in ev.items():
        s=e.model[0]
        print(f'{name:10} {s.brier():.6f} {s.logloss():.6f} {ece(s):.6f} {e.multi_sq/n:.6f} {e.multi_loss/n:.6f} {e.multi_hits/n:.2%}')
    print('\nLEAGUE | SCORED/TARGET | O15 HYBRID/V1/LEAGUE LOGLOSS | 1X2 V1/LEAGUE LOGLOSS')
    for comp,es in sorted(leagues.items()):
        check_equal(es)
        k=es['v1'].n
        if not k:
            print(f'{comp:30} 0/{es["v1"].target} insufficient evidence')
            continue
        o='/'.join(f'{es[key].model[0].logloss():.6f}' for key in ('hybrid','v1','league'))
        x='/'.join(f'{es[key].multi_loss/k:.6f}' for key in ('v1','league'))
        print(f'{comp:30} {k}/{es["v1"].target} {o} {x}')
    print('\nO15 CALIBRATION | MODEL | BIN | N | MEAN P | ACTUAL RATE')
    for name,e in ev.items():
        for i,(k,sp,sy) in enumerate(e.model[0].bins):
            if k: print(f'{name:10} {i/10:.1f}-{(i+1)/10:.1f} {k:5} {sp/k:.2%} {sy/k:.2%}')
    h=ev['hybrid'].model[0]
    passes=all(h.logloss()<ev[key].model[0].logloss() and h.brier()<ev[key].model[0].brier() for key in ('v1','league'))
    print('\nPREDECLARED DESCRIPTIVE CHECK:', 'PASS' if passes else 'NOT PASSED')
    print('Rule: hybrid Over 1.5 must beat BOTH V1 and league on BOTH log loss and Brier. No significance claim or automatic promotion.')
    print('1X2 and double chance: unchanged V1 by construction.')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--self-test',action='store_true')
    mode.add_argument('--evaluate',action='store_true')
    args=parser.parse_args()
    from src import model
    from src.fixture_identity import COUNTRY_LEAGUES,canonical_history_team
    observed=tuple(getattr(model,k,None) for k in ('MIN_HISTORY_MATCHES','MAX_GOALS','HOME_ADVANTAGE_MULT_HOME','HOME_ADVANTAGE_MULT_AWAY','PROB_FLOOR','PROB_CAP'))
    if observed!=EXPECTED: raise RuntimeError(f'V1 constants changed: {observed}')
    tests(model)
    if args.self_test:return
    supported={league for mapping in COUNTRY_LEAGUES.values() for league in mapping.values()}
    print('FROZEN MODEL: Over 1.5 = 0.5*V1 + 0.5*smoothed prior league frequency; 1X2/DC = V1.')
    print(f'Holdout window: {START} to {END} (exclusive); earlier holdout days update history only after that day is scored.')
    for path in (Path(__file__),Path(v1.__file__),Path(model.__file__),ROOT/'src'/'fixture_identity.py'):
        print(f'SHA256 {path.name}: {hashlib.sha256(path.read_bytes()).hexdigest()}')
    con=sqlite3.connect((ROOT/'data'/'real_football.db').resolve().as_uri()+'?mode=ro',uri=True)
    try:
        con.execute('PRAGMA query_only=ON'); con.execute('BEGIN')
        total=con.execute('SELECT COUNT(*) FROM team_matches').fetchone()[0]
        raw=con.execute('SELECT COUNT(*) FROM team_matches WHERE substr(kickoff_utc,1,10)>=? AND substr(kickoff_utc,1,10)<?',(START.isoformat(),END.isoformat())).fetchone()[0]
        print(f'Total historical rows: {total} | Raw holdout rows in window: {raw}')
        rows,audit=load(con,canonical_history_team,supported)
    finally:
        con.close()
    print('History audit:',dict(audit))
    print('Usable pre-holdout rows:',sum(r[0]<START for r in rows))
    print('Usable holdout rows:',sum(START<=r[0]<END for r in rows))
    if rows: print('Latest usable date:',rows[-1][0])
    # Verify the previously reported baseline before scoring any holdout.
    dev,_=v1.walk(rows,model,start=v1.START,end=START)
    if (dev.target,dev.n)!=(7106,6737) or abs(dev.model[0].logloss()-.54995)>0.0000051 or abs(dev.multi_loss/dev.n-1.02667)>0.0000051:
        raise RuntimeError('Development baseline differs from prior run; holdout not scored. Inspect database/source drift.')
    print('Development baseline reproduction: PASS')
    ev,leagues=walk(rows,model)
    report(ev,leagues)
    print('\nREAD ONLY: no source/database edits, no live requests. Historical scores assumed available by following day; no historical odds or profit simulation. Do not retune using this holdout and call it independent.')

if __name__=='__main__':main()
