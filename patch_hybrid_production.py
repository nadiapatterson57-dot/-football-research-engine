"""Preview-first integration of the frozen hybrid. No network, booking or DB writes.
Requires the original validated V1 model and backtest files in the project root.
"""
import argparse
import ast
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import sys
import types

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
MARK = '# frozen hybrid v2 production'


def definition(source, name):
    nodes = [n for n in ast.parse(source).body
             if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == name]
    if len(nodes) != 1:
        raise RuntimeError(f'Expected one definition: {name}')
    return ast.get_source_segment(source, nodes[0])


def proposed(old, backtest, frozen):
    # Copy the validated mathematics, rather than inventing a new formula.
    loader = definition(backtest, 'load_rows').replace(
        'def load_rows(con, canonical, supported):',
        'def _load_prior_rows(con, canonical, supported, cutoff):').replace('END.isoformat()', 'cutoff.isoformat()').replace('day >= END', 'day >= cutoff')
    history = definition(backtest, 'History').replace('class History:', 'class _HybridHistory:').replace('len(MARKETS)', '6').replace('enumerate(outcomes(', 'enumerate(_history_outcomes(')
    outcome = definition(backtest, 'outcomes').replace('def outcomes(', 'def _history_outcomes(')
    blend = definition(frozen, 'hybrid').replace('def hybrid(', 'def _frozen_blend(')
    original = definition(old, 'analyse')
    if old.count(original) != 1 or MARK in old:
        raise RuntimeError('Unexpected model source; stop for review')
    return old.replace(original, '\n\n'.join([
        MARK+'\nfrom datetime import datetime, timezone\nfrom collections import Counter\nfrom math import isfinite\nfrom .fixture_identity import COUNTRY_LEAGUES\nimport sys as _hybrid_sys',
        outcome, history, loader, blend, PRODUCTION]), 1)


PRODUCTION = '''MODEL_VERSION = "hybrid_v2"


def _analyse_at(con, now, max_age):
    supported = {league for mapping in COUNTRY_LEAGUES.values() for league in mapping.values()}
    rows, audit = _load_prior_rows(con, canonical_history_team, supported, now.date())
    histories = defaultdict(_HybridHistory)
    for day, comp, h, a, hg, ag in rows:
        if day >= now.date():
            raise RuntimeError("History cutoff violation")
        histories[comp].add(h, a, hg, ag)
    fixtures = con.execute("""
        SELECT event_id, competition, home_team, away_team, raw_json
        FROM fixtures WHERE status='not start'
        AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?)
        ORDER BY event_id
    """, (now.isoformat(), now.isoformat(), f"-{max_age} minutes", now.isoformat())).fetchall()
    results = []
    model = _hybrid_sys.modules[__name__]
    for event_id, comp, home, away, raw in fixtures:
        result = dict(event_id=event_id, home=home, away=away, competition=comp,
                      status="no history", probabilities=None, reason=None)
        fd_comp = fixture_history_competition(raw)
        if fd_comp is None:
            result["reason"] = "unsupported or unidentified country/tournament"
        else:
            h, a = (canonical_history_team(fd_comp, resolve_team(t)) for t in (home, away))
            if h == a:
                raise RuntimeError(f"Canonical fixture self-match: {event_id}")
            hist = histories[fd_comp]
            hs, aws = hist.teams.get(h), hist.teams.get(a)
            if not hs or not aws or hist.goals <= 0:
                result["reason"] = "team(s) not in usable historical data for this competition"
            elif min(hs[0], aws[0]) < MIN_HISTORY_MATCHES:
                result["status"] = "insufficient history"
                result["reason"] = f"home={hs[0]} away={aws[0]} matches < {MIN_HISTORY_MATCHES}"
            else:
                p, b = hist.predict(h, a, model)
                q = _frozen_blend(p, b)
                if any(not isfinite(x) or not 0 <= x <= 1 for x in q):
                    raise ValueError("Invalid hybrid probabilities")
                # Preserve the existing public probability keys and market layout.
                result["status"] = "modelled"
                result["probabilities"] = {
                    "over15": q[0], "home_win": q[1], "away_win": q[3],
                    "double_1x": q[4], "double_x2": q[5],
                    "_market": {kind: _market_probability(con, event_id, kind)
                                for kind in ("over15", "1x2")},
                    "_reasons": {
                        "over15": (f"Poisson V1 {p[0]:.1%}; smoothed prior league rate {b[0]:.1%}; "
                                   f"equal-weight hybrid {q[0]:.1%}."),
                        "home_win": f"Dated V1; prior matches: {home} {hs[0]}, {away} {aws[0]}.",
                        "away_win": f"Dated V1; prior matches: {home} {hs[0]}, {away} {aws[0]}."
                    }
                }
        results.append(result)
    return results


def analyse():
    """Frozen hybrid; prior calendar dates only, current snapshot eligibility."""
    from os import environ
    max_age = int(environ.get("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES", "30"))
    if not 1 <= max_age <= 1440:
        raise ValueError("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES must be 1..1440")
    now = datetime.now(timezone.utc)
    with connect() as con:
        # Keep fixtures, odds and history on a consistent read snapshot.
        if not con.in_transaction:
            con.execute("BEGIN")
        return _analyse_at(con, now, max_age)
'''


def candidate_module(text):
    name = 'src._hybrid_candidate_preview'
    module = types.ModuleType(name)
    module.__package__ = 'src'
    sys.modules[name] = module
    try:
        exec(compile(text, 'candidate_model.py', 'exec'), module.__dict__)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def synthetic(candidate, baseline, shadow, frozen):
    db = sqlite3.connect(':memory:')
    db.executescript('''CREATE TABLE team_matches(event_id,competition,home_team,away_team,home_goals INTEGER,away_goals INTEGER,kickoff_utc);
    CREATE TABLE fixtures(event_id,competition,home_team,away_team,raw_json,status,kickoff_utc,updated_at);
    CREATE TABLE odds(event_id,market,selection,odds REAL);''')
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    for i in range(5):
        db.execute('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?)', (str(i),'Test','A','B',2,i%2,f'2026-12-{i+1:02d}'))
    for eid, kickoff, updated, status, away, raw in [
        ('ok','13:00','11:50','not start','B','yes'),
        ('past','11:00','11:50','not start','B','yes'),
        ('old','13:00','11:29','not start','B','yes'),
        ('stale','13:00','11:50','stale','B','yes'),
        ('missing','13:00','11:50','not start','C','yes'),
        ('unsupported','13:00','11:50','not start','B','no')]:
        db.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?,?)',(eid,'Test','A',away,raw,status,'2026-12-14 '+kickoff+':00','2026-12-14 '+updated+':00'))
    db.executemany('INSERT INTO odds VALUES(?,?,?,?)',[('ok','Over/Under','Over 1.5',1.5),('ok','Over/Under','Under 1.5',3.)])
    attrs = {k:getattr(candidate,k) for k in ('COUNTRY_LEAGUES','canonical_history_team','resolve_team','fixture_history_competition')}
    try:
        candidate.COUNTRY_LEAGUES={'X':{'Y':'Test'}}
        candidate.canonical_history_team=lambda c,t:t
        candidate.resolve_team=lambda t:t
        candidate.fixture_history_competition=lambda r:'Test' if r=='yes' else None
        def run(): return {r['event_id']:r for r in candidate._analyse_at(db,now,30)}
        before = run()
        assert set(before)=={'ok','missing','unsupported'}
        assert before['missing']['probabilities'] is None and before['unsupported']['probabilities'] is None
        hist = shadow.prior_histories(db,now.date(),lambda c,t:t,{'Test'})[0]['Test']
        p,b=hist.predict('A','B',baseline)
        q=frozen.hybrid(p,b)
        probs=before['ok']['probabilities']
        assert tuple(probs[k] for k in ('over15','home_win','away_win','double_1x','double_x2')) == tuple(q[i] for i in (0,1,3,4,5))
        assert probs['_market']['over15']=={'Over 1.5':2/3,'Under 1.5':1/3}
        db.executemany('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?)', [('same','Test','A','B',90,0,'2026-12-14'),('later','Test','A','B',0,90,'2026-12-15'),('duplicate','Test','A','B',2,0,'2026-12-01')])
        assert run()==before
        db.execute('INSERT INTO team_matches VALUES(?,?,?,?,?,?,?)',('conflict','Test','A','B',0,0,'2026-12-01'))
        try: run()
        except ValueError as e: assert 'Conflicting' in str(e)
        else: raise AssertionError('Conflicting historical duplicate accepted')
    finally:
        for k,v in attrs.items(): setattr(candidate,k,v)
        db.close()
    print('Production synthetic tests passed: exact blend, V1 outputs, market layout, freshness, history cutoff, duplicate protection.')


def preview(candidate, baseline, shadow, frozen, identity, resolve_team, con, now, age):
    supported = {league for mapping in identity.COUNTRY_LEAGUES.values() for league in mapping.values()}
    histories, rows, audit = shadow.prior_histories(con,now.date(),identity.canonical_history_team,supported)
    fresh = shadow.fresh_fixtures(con,now,age)
    actual = {r['event_id']:r for r in candidate._analyse_at(con,now,age)}
    assert set(actual)=={r[0] for r in fresh}, 'Fixture eligibility mismatch'
    counts=Counter(); max_delta=0.
    for eid,label,home,away,raw in fresh:
        r=actual[eid]; comp=identity.fixture_history_competition(raw)
        if (r['home'],r['away'],r['competition'])!=(home,away,label): raise RuntimeError('Fixture metadata mismatch')
        pair=None
        if comp is not None:
            h,a=(identity.canonical_history_team(comp,resolve_team(t)) for t in (home,away))
            pair=histories[comp].predict(h,a,baseline)
        if pair is None:
            assert r['status']!='modelled' and r['probabilities'] is None
            if comp is not None:
                counts['insufficient supported']+=1
                print('Unmodelled supported:',comp,home,'vs',away,'|',r['reason'])
            else: counts['unsupported']+=1
            continue
        assert r['status']=='modelled'
        p,b=pair; q=frozen.hybrid(p,b); probs=r['probabilities']
        for key,idx in zip(('over15','home_win','away_win','double_1x','double_x2'),(0,1,3,4,5)):
            delta=abs(probs[key]-q[idx]); max_delta=max(max_delta,delta)
            if delta>1e-12: raise RuntimeError(f'Frozen shadow mismatch {eid} {key}')
        for kind in ('over15','1x2'):
            expected=baseline._market_probability(con,eid,kind)
            assert probs['_market'][kind]==expected
            counts[kind+' complete']+=bool(expected)
        counts['modelled']+=1
    print('UTC:',now.isoformat(),'| history cutoff:',now.date())
    print('Prior rows:',len(rows),'| history audit:',dict(audit))
    print('Fresh fixtures:',len(fresh),'| model status:',dict(counts))
    print('Maximum absolute probability difference vs frozen shadow:',max_delta)
    print('DB counts:',{t:con.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in ('team_matches','predictions_log','fixtures','odds')})
    if not counts['modelled']:
        print('No modelled fixtures available for parity verification. Refresh fixtures first.')
        return False
    print('Production candidate vs frozen shadow: PASS (all modelled fixtures)')
    return True


def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(); g.add_argument('--self-test',action='store_true'); g.add_argument('--apply',action='store_true')
    args=p.parse_args()
    import preview_hybrid_live as shadow
    shadow.verify_sources()
    from src import model, fixture_identity
    from src.team_aliases import resolve_team
    import backtest_hybrid_holdout as frozen
    path=ROOT/'src'/'model.py'; original=path.read_bytes()
    text=proposed(original.decode('utf-8-sig'),(ROOT/'backtest_poisson_v1.py').read_text(encoding='utf-8'),(ROOT/'backtest_hybrid_holdout.py').read_text(encoding='utf-8'))
    candidate=candidate_module(text)
    synthetic(candidate,model,shadow,frozen)
    if args.self_test: return
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=age<=1440: raise ValueError('Snapshot age must be 1..1440 minutes')
    con=sqlite3.connect((ROOT/'data'/'real_football.db').resolve().as_uri()+'?mode=ro',uri=True)
    try:
        con.execute('PRAGMA query_only=ON'); con.execute('BEGIN')
        passed=preview(candidate,model,shadow,frozen,fixture_identity,resolve_team,con,datetime.now(timezone.utc),age)
    finally: con.close()
    if not args.apply:
        print('PREVIEW ONLY: no database or source changes.'); return
    if not passed: raise RuntimeError('Cannot apply without fresh modelled parity sample')
    if path.read_bytes()!=original: raise RuntimeError('Source changed during preview')
    backup=path.with_name(path.name+'.bak_frozen_v1_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    backup.write_bytes(original)
    tmp=path.with_name(path.name+'.hybrid_tmp')
    try:
        tmp.write_bytes(text.encode('utf-8')); tmp.replace(path)
    finally:
        if tmp.exists(): tmp.unlink()
    print('Backup:',backup,'| SHA256:',sha256(original).hexdigest())
    print('APPLIED: model.py only. Database unchanged. No network or booking requests.')
    print('Historical fingerprint checks now intentionally reject modified model.py; retain original backup for reproducing V1 holdout.')

if __name__=='__main__': main()
