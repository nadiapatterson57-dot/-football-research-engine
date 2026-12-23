"""Read-only shadow comparison of the frozen hybrid against installed V1.
No holdout rescoring, network, booking, grading, or source modifications.
Run beside the existing backtest scripts in the project root.
"""
import sys
sys.dont_write_bytecode = True
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone, date
from hashlib import sha256
from math import isfinite
from os import environ
from pathlib import Path
import sqlite3

import backtest_poisson_v1 as v1
import backtest_hybrid_holdout as frozen

ROOT = Path(__file__).resolve().parent
HASHES = {
    'backtest_poisson_v1.py': '9b7d35c2bc94a89ea22fc912211a7c341b7444bb40a63aa88b14003f5fd1b105',
    'backtest_hybrid_holdout.py': '26df1b2a0df2d6bdef675610a708c0d89aa8d982f0797b70833675c8ad59fa17',
    'src/model.py': '2f795b21c96a581e4d0fc69f305c9112ef8398111bcde47ccb667d3406fa5d15',
    'src/fixture_identity.py': 'f6568892edfd580fb85f4fe7314dfd5bd55789973ae2aefd57d334d67aea424a',
}


def verify_sources():
    for name, expected in HASHES.items():
        actual = sha256((ROOT / name).read_bytes()).hexdigest()
        if actual != expected:
            raise RuntimeError(f'Source differs from holdout record: {name}; SHA256 {actual}. Stop for review.')
    print('Frozen source fingerprints: PASS (4 files)')


def prior_histories(con, cutoff, canonical, supported):
    # Exactly the holdout loader's date convention. This is the prediction
    # date, NOT the future fixture date. No same-day results may enter.
    old = v1.END
    try:
        v1.END = cutoff
        rows, audit = v1.load_rows(con, canonical, supported)
    finally:
        v1.END = old
    histories = defaultdict(v1.History)
    for day, comp, h, a, hg, ag in rows:
        if day >= cutoff:
            raise RuntimeError('History cutoff violation')
        histories[comp].add(h, a, hg, ag)
    return histories, rows, audit


def legacy_prediction(model, strengths, avg, home, away):
    h, a = strengths.get(home), strengths.get(away)
    if not h or not a or avg <= 0 or min(h['matches'], a['matches']) < model.MIN_HISTORY_MATCHES:
        return None
    lh = h['attack'] * a['defence'] * avg * model.HOME_ADVANTAGE_MULT_HOME
    la = a['attack'] * h['defence'] * avg * model.HOME_ADVANTAGE_MULT_AWAY
    po, ph, pa = model._probabilities(lh, la)
    pd = 1.0 - ph - pa
    clamp = lambda p: min(max(p, model.PROB_FLOOR), model.PROB_CAP)
    return (po, ph, pd, pa, clamp(ph + pd), clamp(pa + pd))


def fresh_fixtures(con, now, max_age):
    # Same eligibility conditions as lifecycle V1, but freeze the clock.
    return con.execute('''SELECT event_id,competition,home_team,away_team,raw_json
        FROM fixtures WHERE status='not start'
        AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?)
        ORDER BY event_id''', (now.isoformat(), now.isoformat(), f'-{max_age} minutes', now.isoformat())).fetchall()


def tests(model):
    v1.tests(model)
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE team_matches(event_id,competition,home_team,away_team,home_goals INTEGER,away_goals INTEGER,kickoff_utc)')
    day = date(2026, 12, 14)
    rows = [(str(i),'Test','A','B',2,0,f'2026-12-{i+1:02d}') for i in range(5)]
    db.executemany('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?)', rows)
    get = lambda: prior_histories(db,day,lambda c,t:t,{'Test'})[0]['Test']
    h = get(); p,b = h.predict('A','B',model)
    assert h.played == 5 and b[0] == 6/7
    q = frozen.hybrid(p,b)
    assert q[0] == (p[0]+b[0])/2 and q[1:] == p[1:]
    assert legacy_prediction(model,*model._team_strengths(db,'Test'),'A','B') == p
    db.executemany('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?)', [('same','Test','A','B',0,90,'2026-12-14'),('later','Test','A','B',90,0,'2026-12-15')])
    assert get().predict('A','B',model) == (p,b)
    # Same-date identical duplicate must not be counted twice.
    db.execute('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?)', ('dup',*rows[0][1:]))
    assert get().played == 5
    db.execute('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?)', ('conflict','Test','A','B',0,1,'2026-12-01'))
    try: get()
    except ValueError as exc: assert 'Conflicting' in str(exc)
    else: raise AssertionError('Conflicting duplicate accepted')
    db.execute('CREATE TABLE fixtures(event_id,competition,home_team,away_team,raw_json,status,kickoff_utc,updated_at)')
    now = datetime(2026,12,14,12,tzinfo=timezone.utc)
    for eid, status, kickoff, updated in [('ok','not start','2026-12-14 13:00:00','2026-12-14 11:50:00'),('past','not start','2026-12-14 11:00:00','2026-12-14 11:50:00'),('old','not start','2026-12-14 13:00:00','2026-12-14 11:29:00'),('stale','stale','2026-12-14 13:00:00','2026-12-14 11:50:00'),('future','not start','2026-12-14 13:00:00','2026-12-14 12:01:00')]:
        db.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?,?)',(eid,'Test','A','B','{}',status,kickoff,updated))
    assert [r[0] for r in fresh_fixtures(db,now,30)] == ['ok']
    db.close()
    print('Shadow tests passed: same-day/future exclusion, smoothing, frozen blend, V1 parity, duplicates, fixture eligibility.')


def audit(con, now, model, identity, resolve_team, max_age):
    supported = {league for mapping in identity.COUNTRY_LEAGUES.values() for league in mapping.values()}
    histories, rows, history_audit = prior_histories(con,now.date(),identity.canonical_history_team,supported)
    print('Prediction UTC:',now.isoformat())
    print('History date cutoff (exclusive):',now.date())
    print('Usable prior rows:',len(rows),'| Latest usable date:',rows[-1][0] if rows else None)
    print('History audit:',dict(history_audit))
    print('Historical rows:',con.execute('SELECT COUNT(*) FROM team_matches').fetchone()[0])
    print('Prediction logs:',con.execute('SELECT COUNT(*) FROM predictions_log').fetchone()[0])
    print('Snapshot max age:',max_age,'minutes')
    fixtures = fresh_fixtures(con,now,max_age)
    print('Fresh upcoming fixtures:',len(fixtures))
    if not fixtures:
        print('No fresh fixtures. Refresh collection and run the preview immediately. No comparison made.')
        return
    cache = {}; counts = Counter(); by_league = defaultdict(Counter); delta=[]; cutoff_delta=[]; dc_delta=[]
    for eid, label, home, away, raw in fixtures:
        comp = identity.fixture_history_competition(raw)
        if comp is None:
            counts['unsupported'] += 1
            continue
        counts['supported'] += 1; tally = by_league[comp]; tally['supported'] += 1
        h,a = (identity.canonical_history_team(comp,resolve_team(t)) for t in (home,away))
        if h == a: raise RuntimeError(f'Canonical fixture self-match: {eid}')
        if comp not in cache: cache[comp] = model._team_strengths(con,comp)
        legacy = legacy_prediction(model,*cache[comp],h,a)
        pair = histories[comp].predict(h,a,model)
        if legacy is not None: counts['legacy'] += 1; tally['legacy'] += 1
        if pair is None:
            counts['candidate insufficient'] += 1
            if legacy is not None: counts['lost'] += 1
            continue
        p,b = pair; q = frozen.hybrid(p,b)
        if not all(isfinite(x) and 0<=x<=1 for x in q): raise RuntimeError('Invalid candidate probabilities')
        if q[1:] != p[1:] or abs(q[0]-(p[0]+b[0])/2)>1e-12: raise RuntimeError('Frozen formula mismatch')
        counts['candidate'] += 1; tally['candidate'] += 1
        delta.append(q[0]-p[0])
        if legacy is not None:
            counts['common'] += 1
            cutoff_delta.append(abs(p[0]-legacy[0]))
            dc_delta.append(max(abs(x-y) for x,y in zip(p[1:],legacy[1:])))
        else: counts['gained'] += 1
        for name in ('over15','1x2'):
            if model._market_probability(con,eid,name): counts[name+' complete'] += 1
    print('COMPETITION | SUPPORTED / LEGACY / DATED HYBRID')
    for comp,t in sorted(by_league.items()): print(f'{comp:28} {t["supported"]:4} / {t["legacy"]:4} / {t["candidate"]:4}')
    print('Counts:',dict(counts))
    if delta:
        print('Mean hybrid minus dated V1 Over15 (percentage points):',round(100*sum(delta)/len(delta),6))
        print('Largest absolute blend change (percentage points):',round(100*max(map(abs,delta)),6))
    if cutoff_delta:
        print('Largest absolute date-filter-only Over15 change:',max(cutoff_delta))
        print('Largest absolute date-filter-only 1X2/DC change:',max(dc_delta))
    print('Frozen blend and unchanged dated V1 1X2/DC: PASS')
    print('Shadow comparison only; no result scoring or profitability inference.')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test',action='store_true')
    args=parser.parse_args()
    verify_sources()
    from src import model, fixture_identity
    from src.team_aliases import resolve_team
    tests(model)
    if args.self_test: return
    age=int(environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=age<=1440: raise ValueError('Snapshot age must be 1..1440 minutes')
    con=sqlite3.connect((ROOT/'data'/'real_football.db').resolve().as_uri()+'?mode=ro',uri=True)
    try:
        con.execute('PRAGMA query_only=ON')
        con.execute('BEGIN')
        audit(con,datetime.now(timezone.utc),model,fixture_identity,resolve_team,age)
    finally: con.close()
    print('READ ONLY: production V1 remains unchanged. No network or booking requests.')

if __name__=='__main__': main()
