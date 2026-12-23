"""Read-only coverage diagnostics for the installed frozen Hybrid V2.
No network, imports of match results, model edits, grades or bookings.
Run just after collecting fixtures; respects the actual model freshness window.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'real_football.db'


def audit(con, model, identity, now, age):
    if model.MODEL_VERSION != 'hybrid_v2':
        raise RuntimeError('Expected frozen production Hybrid V2')
    supported = {v for m in identity.COUNTRY_LEAGUES.values() for v in m.values()}
    prior, history_audit = model._load_prior_rows(con, identity.canonical_history_team, supported, now.date())
    counts = Counter((comp, team) for _, comp, h, a, _, _ in prior for team in (h, a))
    league_counts = Counter(c for _, c, *_ in prior)
    fixtures = con.execute('''SELECT event_id, home_team, away_team, raw_json
        FROM fixtures WHERE status='not start'
        AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?)
        ORDER BY event_id''', (now.isoformat(), now.isoformat(), f'-{age} minutes', now.isoformat())).fetchall()
    results = model._analyse_at(con, now, age)
    by_id = {r['event_id']: r for r in results}
    if len(by_id) != len(results) or set(by_id) != {r[0] for r in fixtures}:
        raise RuntimeError('Model and audit fixture eligibility differ; stop')
    groups = defaultdict(Counter)
    total = Counter()
    missing = []
    raw_buckets = dict(con.execute('SELECT competition, COUNT(*) FROM team_matches GROUP BY competition'))
    for eid, h, a, raw in fixtures:
        country, cat, tour, tid = identity.fixture_identity(raw)
        comp = identity.fixture_history_competition(raw)
        r = by_id[eid]
        key = (country or '(unknown)', cat or '-', tour or '(unknown)', tid or '-', comp or '-')
        if r['status'] == 'modelled':
            if not comp: raise RuntimeError('Modelled fixture without mapped identity')
            reason = 'modelled'
        elif not all((country, cat, tour, tid)):
            reason = 'incomplete provider identity'
        elif comp is None:
            reason = 'unmapped competition'
        else:
            ch, ca = (identity.canonical_history_team(comp, model.resolve_team(t)) for t in (h, a))
            nh, na = counts[comp, ch], counts[comp, ca]
            if not league_counts[comp]: reason = 'mapped league has no usable history'
            elif min(nh, na) == 0: reason = 'team absent from usable history'
            elif min(nh, na) < model.MIN_HISTORY_MATCHES: reason = 'team below minimum history'
            else: reason = 'other model exclusion'
            missing.append((comp, eid, h, a, ch, ca, nh, na, r.get('reason') or '-'))
        total[reason] += 1
        groups[key][reason] += 1
    return dict(total), groups, missing, league_counts, history_audit, raw_buckets, len(prior)


def report(data, now, age):
    total, groups, missing, leagues, history_audit, raw_buckets, n = data
    num = sum(total.values()); good = total.get('modelled', 0)
    print('COVERAGE AUDIT | UTC:', now.isoformat(), '| max snapshot age:', age)
    print('Usable prior history:', n, '| loader audit:', dict(history_audit))
    print('Eligible fixtures:', num, '| modelled:', good, '| excluded:', num-good,
          '| coverage:', f'{100*good/num:.2f}%' if num else 'N/A')
    if not num: print('No eligible fresh fixtures. Refresh fixtures first; do not infer league coverage from this run.')
    print('Exclusions by reason:', total)
    print('\nCOMPETITIONS RANKED BY UNMODELLED FIXTURE COUNT')
    for (country, cat, tour, tid, comp), c in sorted(groups.items(), key=lambda x: (-(sum(x[1].values())-x[1]['modelled']), x[0])):
        size = sum(c.values()); modelled = c.get('modelled', 0)
        print(f'{country} | {tour} | category={cat} tournament={tid} | mapped={comp} | total={size} modelled={modelled} excluded={size-modelled} | {dict(c)}')
    print('\nMAPPED COMPETITION EXCLUSIONS (exact canonical team counts)')
    for comp,eid,h,a,ch,ca,nh,na,why in sorted(missing):
        print(f'{comp} | {eid} | {h} vs {a} | {ch} ({nh}) / {ca} ({na}) | {why}')
    if not missing: print('None')
    print('\nHISTORICAL BUCKETS (raw stored rows / usable prior rows)')
    for comp, count in sorted(raw_buckets.items(), key=lambda x: str(x[0])):
        print(f'{comp}: {count} / {leagues.get(comp, 0)}')
    print('READ ONLY. No fuzzy aliases inferred, no history imported, no model or predictions changed.')


def self_test():
    now = datetime(2026,12,15,12,tzinfo=timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp)/'test.db'
        with closing(sqlite3.connect(db)) as con:
            con.executescript('CREATE TABLE fixtures(event_id TEXT, home_team TEXT, away_team TEXT, raw_json TEXT, status TEXT, kickoff_utc TEXT, updated_at TEXT); CREATE TABLE team_matches(competition TEXT);')
            for i,raw in enumerate(('mapped','unmapped','bad','mapped','mapped','mapped')):
                con.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?)',(str(i),'A','B' if i!=3 else 'C',raw,'not start','2026-12-16T00:00:00+00:00' if i!=4 else '2026-12-14T00:00:00+00:00',now.isoformat() if i!=5 else '2026-12-15T10:00:00+00:00'))
            con.execute("INSERT INTO team_matches VALUES('League')")
            con.commit()
        before = sha256(db.read_bytes()).hexdigest()
        identity = SimpleNamespace(COUNTRY_LEAGUES={'x':{'y':'League'}},canonical_history_team=lambda c,t:t,fixture_history_competition=lambda raw:'League' if raw=='mapped' else None,fixture_identity=lambda raw:('','','','') if raw=='bad' else ('Country','cat',raw,'tour'))
        rows=[(now.date(), 'League','A','B',1,0)]*5
        model=SimpleNamespace(MODEL_VERSION='hybrid_v2',MIN_HISTORY_MATCHES=5,resolve_team=lambda t:t,_load_prior_rows=lambda *args:(rows,{}),_analyse_at=lambda *args:[{'event_id':str(i),'status':'modelled' if i==0 else 'no history','reason':'test'} for i in range(4)])
        with closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)) as con:
            con.execute('PRAGMA query_only=ON'); con.execute('BEGIN')
            result=audit(con,model,identity,now,30)
            assert result[0]=={'modelled':1,'unmapped competition':1,'incomplete provider identity':1,'team absent from usable history':1}
            assert result[2][0][6:8]==(5,0)
            model._analyse_at=lambda *args:[]
            try: audit(con,model,identity,now,30)
            except RuntimeError: pass
            else: raise AssertionError('Expected eligibility mismatch')
        assert sha256(db.read_bytes()).hexdigest()==before
    print('Coverage tests passed: mapping, missing team, missing identity, stale and past exclusion, eligibility parity, read-only database hash.')


def main():
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument('--self-test',action='store_true'); args=parser.parse_args()
    if args.self_test: self_test(); return
    from src import model, fixture_identity as identity
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=age<=1440: raise ValueError('Invalid snapshot freshness limit')
    paths=[ROOT/'src'/name for name in ('model.py','fixture_identity.py','team_aliases.py')]
    hashes=tuple(sha256(p.read_bytes()).hexdigest() for p in paths)
    with closing(sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as con:
        con.execute('PRAGMA query_only=ON'); con.execute('BEGIN')
        now=datetime.now(timezone.utc); data=audit(con,model,identity,now,age)
        if hashes!=tuple(sha256(p.read_bytes()).hexdigest() for p in paths): raise RuntimeError('Model sources changed during audit')
        report(data,now,age)
        print('Source SHA256:', hashes)

if __name__=='__main__': main()
