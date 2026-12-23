"""Preview-first alias-only extension for installed Hybrid V2. No DB writes/network.
Run from project root. --apply backs up and atomically changes fixture_identity.py only.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
IDENTITY = ROOT / 'src' / 'fixture_identity.py'
MODEL = ROOT / 'src' / 'model.py'
TEAM = ROOT / 'src' / 'team_aliases.py'
DB = ROOT / 'data' / 'real_football.db'
EXPECTED = ('f6568892edfd580fb85f4fe7314dfd5bd55789973ae2aefd57d334d67aea424a',
            '632bf349b7999049ddb6cb2b7f86309c823ba465595ec43c483691cbd36cfe89',
            'b53b288f0696c7cd79cca6a197e770fa7e7ce7bbc2bd862082490c4484db9883')
ALIASES = (('Primera Division','Athletic Bilbao','Athletic Club'),
           ('Segunda Division','RC Celta Fortuna','Celta B'),
           ('Primeira Liga','FC Famalicao','FC Famalicão'))


def digest(data):
    return sha256(data).hexdigest()


def namespace(source):
    ns = {}
    exec(compile(source, str(IDENTITY), 'exec'), ns)
    return ns


def propose(source, resolve):
    ns = namespace(source)
    mapping = ns['TEAM_EQUIVALENTS']
    canonical = ns['canonical_history_team']
    additions = []
    for comp, alias, target in ALIASES:
        if resolve(alias) != alias or canonical(comp,target) != target:
            raise RuntimeError(f'Unexpected alias chain: {comp}: {alias} -> {target}')
        if alias in mapping.get(comp,{}):
            raise RuntimeError(f'Alias already present or conflicts: {comp}: {alias}')
        additions.append(f'TEAM_EQUIVALENTS.setdefault({comp!r}, {{}})[{alias!r}] = {target!r}')
    text = source + '\n\n# Team aliases V3: exact, competition-scoped fixture names.\n' + '\n'.join(additions) + '\n'
    candidate = namespace(text)
    for comp, alias, target in ALIASES:
        if candidate['canonical_history_team'](comp, alias) != target:
            raise RuntimeError('Candidate mapping failure')
    return text, candidate


def audit(con, model, identity, candidate, now, age):
    old = identity.canonical_history_team
    new = candidate['canonical_history_team']
    supported = {v for m in identity.COUNTRY_LEAGUES.values() for v in m.values()}
    # Protect all stored history, not just current training rows.
    history = con.execute('SELECT competition,home_team,away_team FROM team_matches').fetchall()
    for comp,h,a in history:
        if (old(comp,h),old(comp,a)) != (new(comp,h),new(comp,a)):
            raise RuntimeError(f'Historical identity would change: {comp}: {h} vs {a}')
    before_rows, before_audit = model._load_prior_rows(con,old,supported,now.date())
    after_rows, after_audit = model._load_prior_rows(con,new,supported,now.date())
    if before_rows != after_rows or before_audit != after_audit:
        raise RuntimeError('Dated training history would change')
    counts = Counter((c,t) for _,c,h,a,_,_ in before_rows for t in (h,a))
    for comp,alias,target in ALIASES:
        n = counts[comp,target]
        print(f'{comp}: {alias} -> {target} | prior matches: {n}')
        if n < model.MIN_HISTORY_MATCHES:
            raise RuntimeError(f'Insufficient target evidence: {target}')
    papers = con.execute('SELECT DISTINCT event_id,competition_key,home_team,away_team,canonical_home,canonical_away FROM paper_predictions').fetchall()
    for eid,comp,h,a,ch,ca in papers:
        for t, saved in ((h,ch),(a,ca)):
            resolved = model.resolve_team(t)
            if old(comp,resolved) != new(comp,resolved) or new(comp,resolved) != saved:
                raise RuntimeError(f'Existing paper identity mismatch: {eid}: {t}')
    before = {r['event_id']:r for r in model._analyse_at(con,now,age)}
    original = model.canonical_history_team
    try:
        model.canonical_history_team = new
        after = {r['event_id']:r for r in model._analyse_at(con,now,age)}
    finally:
        model.canonical_history_team = original
    if set(before) != set(after):
        raise RuntimeError('Fixture eligibility changed unexpectedly')
    old_ids = {eid for eid,r in before.items() if r['status']=='modelled'}
    new_ids = {eid for eid,r in after.items() if r['status']=='modelled'}
    if not old_ids or old_ids-new_ids or any(before[eid]!=after[eid] for eid in old_ids):
        raise RuntimeError('No comparison sample, coverage loss, or existing prediction change')
    gained = new_ids-old_ids
    allowed = {(c,a) for c,a,t in ALIASES}
    supported_count = 0
    for eid, r in after.items():
        raw = con.execute('SELECT raw_json FROM fixtures WHERE event_id=?',(eid,)).fetchone()[0]
        comp = identity.fixture_history_competition(raw)
        supported_count += comp is not None
        if eid in gained:
            if not any((comp,model.resolve_team(t)) in allowed for t in (r['home'],r['away'])):
                raise RuntimeError('Unexpected newly modelled fixture')
            print('NEW:',eid,comp,r['home'],'vs',r['away'])
        elif eid not in new_ids and comp is not None:
            print('REMAINING:',eid,comp,r['home'],'vs',r['away'],r['reason'])
    print('UTC:',now.isoformat(),'| cutoff:',now.date(),'| max age:',age)
    print('History rows:',len(history),'| prior rows:',len(before_rows),'| history SHA256:',digest(repr(before_rows).encode('utf-8')))
    print('Fresh fixtures:',len(before),'| Supported:',supported_count,'| Before:',len(old_ids),'| After:',len(new_ids),'| Gained:',len(gained))
    print('Existing modelled predictions unchanged:',len(old_ids),'| Existing paper fixture identities preserved:',len(papers))
    print('Database counts:',{t:con.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in ('team_matches','predictions_log','paper_predictions')})
    print('Historical identities and dated training rows unchanged: PASS')
    print('Existing modelled probability and explanation parity: PASS')
    return len(gained)


def self_test():
    base = 'TEAM_EQUIVALENTS = {}\ndef canonical_history_team(c,n):\n    return TEAM_EQUIVALENTS.get(c,{}).get(n,n)\n'
    text, ns = propose(base,lambda x:x)
    fn = ns['canonical_history_team']
    for c,a,t in ALIASES:
        assert fn(c,a)==t and fn('other',a)==a and fn(c,t)==t
    assert fn('Segunda Division','Celta Vigo')=='Celta Vigo'
    for source,resolve in ((text,lambda x:x),(base,lambda x:x+' changed')):
        try: propose(source,resolve)
        except RuntimeError: pass
        else: raise AssertionError('Expected conflict rejection')
    print('Alias synthetic tests passed: exact scope, reserve isolation, existing key and resolver-chain rejection.')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(); g.add_argument('--self-test',action='store_true'); g.add_argument('--apply',action='store_true')
    args=p.parse_args(); self_test()
    if args.self_test: return
    original=IDENTITY.read_bytes()
    if (digest(original),digest(MODEL.read_bytes()),digest(TEAM.read_bytes()))!=EXPECTED:
        raise RuntimeError('Source fingerprint mismatch; no changes made (already applied or source changed).')
    from src import model, fixture_identity as identity
    if model.MODEL_VERSION!='hybrid_v2': raise RuntimeError('Unexpected model version')
    source=original.decode('utf-8-sig')
    text, candidate=propose(source,model.resolve_team)
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=age<=1440: raise ValueError('Invalid freshness limit')
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True) as con:
        con.execute('PRAGMA query_only=ON'); con.execute('BEGIN')
        gained=audit(con,model,identity,candidate,datetime.now(timezone.utc),age)
    con.close()
    if not args.apply:
        print('PREVIEW ONLY: no database or source changes.'); return
    if not gained: raise RuntimeError('No fresh fixture improvement to verify; refresh fixtures and rerun.')
    if (digest(IDENTITY.read_bytes()),digest(MODEL.read_bytes()),digest(TEAM.read_bytes()))!=EXPECTED:
        raise RuntimeError('Source changed during preview')
    backup=IDENTITY.with_name(IDENTITY.name+'.bak_alias_v3_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    with backup.open('xb') as f: f.write(original)
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(dir=IDENTITY.parent,delete=False) as f:
            tmp=Path(f.name); f.write(text.encode('utf-8'))
        os.replace(tmp,IDENTITY)
    finally:
        if tmp and tmp.exists(): tmp.unlink()
    print('Backup:',backup,'| SHA256:',digest(original))
    print('New identity SHA256:',digest(IDENTITY.read_bytes()))
    print('APPLIED: fixture_identity.py only. Database and model.py unchanged.')


if __name__=='__main__': main()
