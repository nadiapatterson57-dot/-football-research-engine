"""Prospective statistical observations; no betting, booking or network calls.
Default preview read-only. --record creates an isolated paper_predictions table.
--results-preview never grades; it audits candidate matches for verification.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from math import isfinite
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'real_football.db'
VERSION = 'hybrid_v2'
MARKETS = (('over15','Over/Under','Over 1.5','over15'),
           ('home_win','1X2','Home','1x2'), ('draw','1X2','Draw','1x2'),
           ('away_win','1X2','Away','1x2'), ('double_1x',None,'1X',None),
           ('double_x2',None,'X2',None))
ALIASES = [('Primera Division','Athletic Bilbao','Athletic Club'),
           ('Segunda Division','RC Celta Fortuna','Celta B'),
           ('Primeira Liga','FC Famalicao','FC Famalicão')]
TABLE = 'paper_predictions'
SCHEMA = '''CREATE TABLE IF NOT EXISTS paper_predictions (
 id INTEGER PRIMARY KEY,
 event_id TEXT NOT NULL, model_version TEXT NOT NULL, market TEXT NOT NULL,
 selection TEXT NOT NULL, predicted_prob REAL NOT NULL CHECK(predicted_prob BETWEEN 0 AND 1),
 market_probability REAL, odds REAL, odds_captured_at TEXT,
 competition TEXT NOT NULL, competition_key TEXT NOT NULL,
 category_id TEXT NOT NULL, tournament_id TEXT NOT NULL,
 home_team TEXT NOT NULL, away_team TEXT NOT NULL, canonical_home TEXT NOT NULL, canonical_away TEXT NOT NULL,
 kickoff_utc TEXT NOT NULL, predicted_at_utc TEXT NOT NULL, history_cutoff TEXT NOT NULL,
 fixture_updated_at TEXT NOT NULL, fixture_sha256 TEXT NOT NULL,
 model_sha256 TEXT NOT NULL, identity_sha256 TEXT NOT NULL, aliases_sha256 TEXT NOT NULL,
 history_sha256 TEXT NOT NULL, explanation TEXT,
 result TEXT, graded_at_utc TEXT, result_event_id TEXT,
 UNIQUE(event_id,model_version,market)
)'''
COLS = ('event_id','model_version','market','selection','predicted_prob','market_probability',
        'odds','odds_captured_at','competition','competition_key','category_id','tournament_id',
        'home_team','away_team','canonical_home','canonical_away','kickoff_utc','predicted_at_utc',
        'history_cutoff','fixture_updated_at','fixture_sha256','model_sha256','identity_sha256',
        'aliases_sha256','history_sha256','explanation')


def utc(value):
    try:
        if not isinstance(value,str) or len(value)<16:
            return None
        d=datetime.fromisoformat(value.replace('Z','+00:00'))
        return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
    except (ValueError,TypeError):
        return None


def exists(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone() is not None


def keys(con):
    if not exists(con): return set()
    actual={r[1] for r in con.execute('PRAGMA table_info(paper_predictions)')}
    if not set(COLS+('id','result','graded_at_utc','result_event_id')).issubset(actual):
        raise RuntimeError('Unexpected paper table schema; no changes made')
    return set(con.execute('SELECT event_id,model_version,market FROM paper_predictions'))


def price_snapshot(con, eid, market, expected, now, max_age):
    """Use complete, unique outcomes with valid fresh capture timestamps."""
    found={}
    for sel,price,stamp in con.execute('SELECT selection,odds,captured_at FROM odds WHERE event_id=? AND market=?',(eid,market)):
        if sel not in expected: continue
        t=utc(stamp)
        if sel in found or not isinstance(price,(float,int)) or not isfinite(price) or price<=1 or t is None or not now-timedelta(minutes=max_age)<=t<=now:
            return {}
        found[sel]=(float(price),stamp)
    if set(found)!=set(expected): return {}
    total=sum(1/v[0] for v in found.values())
    return {s:(1/v[0]/total,v[0],v[1]) for s,v in found.items()}


def collect(con, model, identity, now, max_age, hashes):
    if model.MODEL_VERSION!=VERSION: raise RuntimeError('Expected installed hybrid_v2')
    supported={v for m in identity.COUNTRY_LEAGUES.values() for v in m.values()}
    prior,audit=model._load_prior_rows(con,identity.canonical_history_team,supported,now.date())
    digest=sha256(repr(prior).encode('utf-8')).hexdigest()
    old=keys(con)
    rows=[]; counts=Counter(); teamcounts=Counter()
    for day,c,h,a,hg,ag in prior:
        teamcounts[c,h]+=1; teamcounts[c,a]+=1
    for x in model._analyse_at(con,now,max_age):
        counts[x['status']]+=1
        if x['status']!='modelled': continue
        eid=x['event_id']; p=x['probabilities']
        fixture=con.execute('SELECT kickoff_utc,updated_at,raw_json FROM fixtures WHERE event_id=?',(eid,)).fetchone()
        if not fixture: raise RuntimeError('Model fixture absent in snapshot')
        start,updated,raw=fixture; startdt=utc(start); updt=utc(updated)
        if startdt is None or startdt<=now or updt is None or not now-timedelta(minutes=max_age)<=updt<=now:
            raise RuntimeError('Fixture timestamp disagreement')
        comp=identity.fixture_history_competition(raw)
        _,cat,_,tour=identity.fixture_identity(raw)
        if not comp or not cat or not tour: raise RuntimeError('Missing competition identity')
        h,a=(identity.canonical_history_team(comp,model.resolve_team(t)) for t in (x['home'],x['away']))
        if h==a: raise RuntimeError('Canonical self match')
        probs={k:p[k] for k in ('over15','home_win','away_win','double_1x','double_x2')}
        probs['draw']=1-p['home_win']-p['away_win']
        price_groups={'over15':price_snapshot(con,eid,'Over/Under',('Over 1.5','Under 1.5'),now,max_age),
                      '1x2':price_snapshot(con,eid,'1X2',('Home','Draw','Away'),now,max_age)}
        for group,values in price_groups.items():
            if values:
                mp=p['_market'][group]
                if set(mp)!=set(values) or any(abs(mp[k]-v[0])>1e-12 for k,v in values.items()):
                    raise RuntimeError('Bookmaker probability mismatch')
                counts['complete '+group]+=1
        for market,dbmarket,sel,group in MARKETS:
            q=probs[market]
            if not isinstance(q,(int,float)) or not isfinite(q) or not 0<=q<=1: raise RuntimeError('Invalid probability')
            if (eid,VERSION,market) in old:
                counts['already recorded']+=1; continue
            mp,odds,cap=price_groups.get(group,{}).get(sel,(None,None,None))
            reason=p['_reasons'].get(market) or 'Derived from preserved dated V1 outputs.'
            rows.append((eid,VERSION,market,sel,q,mp,odds,cap,x['competition'],comp,cat,tour,x['home'],x['away'],h,a,startdt.isoformat(),now.isoformat(),now.date().isoformat(),updated,sha256(raw.encode('utf-8')).hexdigest(),*hashes,digest,reason))
            counts['new '+market]+=1
            if odds is not None: counts['new observations with price']+=1
    print('History rows:',len(prior),'| audit:',dict(audit),'| history SHA256:',digest)
    print('Prediction UTC:',now.isoformat(),'| cutoff:',now.date(),'| max age:',max_age)
    print('Counts:',dict(counts))
    print('Candidate alias evidence (current lookup count / proposed lookup count):')
    for comp,raw,target in ALIASES:
        before=identity.canonical_history_team(comp,model.resolve_team(raw)); after=identity.canonical_history_team(comp,target)
        print(comp,raw,'=>',before,teamcounts[comp,before],'| proposed:',after,teamcounts[comp,after])
    return rows


def insert(con,rows,now):
    # Insertion is first observation only; do not rewrite predictions.
    if any(utc(r[16])<=now for r in rows): raise RuntimeError('A kickoff passed during recording; rollback and rerun')
    con.execute(SCHEMA)
    con.executemany('INSERT INTO paper_predictions ('+','.join(COLS)+') VALUES ('+','.join('?' for _ in COLS)+')',rows)


def results_preview(con,identity,now):
    if not exists(con): print('No paper observations recorded yet.'); return
    keys(con)
    history_by_id=defaultdict(list); history_by_key=defaultdict(list)
    for eid,comp,h,a,hg,ag,stamp,source in con.execute('SELECT event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc,source FROM team_matches'):
        if not isinstance(stamp,str) or not isinstance(h,str) or not isinstance(a,str) or type(hg) is not int or type(ag) is not int or min(hg,ag)<0: continue
        try: day=datetime.fromisoformat(stamp.replace('Z','+00:00')).date().isoformat()
        except ValueError: continue
        ch=identity.canonical_history_team(comp,h); ca=identity.canonical_history_team(comp,a)
        row=(eid,comp,ch,ca,hg,ag,stamp,source)
        history_by_id[eid].append(row); history_by_key[comp,ch,ca,day].append(row)
    counts=Counter()
    for eid,comp,h,a,start,pred in con.execute('SELECT DISTINCT event_id,competition_key,canonical_home,canonical_away,kickoff_utc,predicted_at_utc FROM paper_predictions WHERE result IS NULL'):
        st,pt=utc(start),utc(pred)
        if not st or not pt or pt>=st: counts['invalid prediction timestamp']+=1; continue
        if st>=now: counts['scheduled future']+=1; continue
        exact=history_by_id[eid]
        if exact:
            if len(exact)==1 and exact[0][1:4]==(comp,h,a) and utc(exact[0][6])==st:
                counts['exact ID and time candidate']+=1
            else: counts['conflicting exact ID']+=1
            continue
        matches=history_by_key[comp,h,a,st.date().isoformat()]
        counts['one date-only candidate' if len(matches)==1 else 'ambiguous date candidates' if matches else 'no result candidate']+=1
    print('Result candidate audit (fixture snapshots, not grades):',dict(counts))
    print('READ ONLY: date-only candidates and exact candidates require verified final-score provenance. No grades written.')


def self_test():
    con=sqlite3.connect(':memory:')
    con.executescript('''CREATE TABLE fixtures(event_id,kickoff_utc,updated_at,raw_json);
      CREATE TABLE odds(event_id,market,selection,odds REAL,captured_at);
      CREATE TABLE team_matches(event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc,source);
      CREATE TABLE predictions_log(id INTEGER); INSERT INTO predictions_log VALUES(1);''')
    now=datetime(2026,12,14,12,tzinfo=timezone.utc)
    cap='2026-12-14 11:55:00'; start='2026-12-14T15:00:00+00:00'
    con.execute('INSERT INTO fixtures VALUES(?,?,?,?)',('e',start,cap,'{}'))
    con.executemany('INSERT INTO odds VALUES(?,?,?,?,?)',[('e','Over/Under','Over 1.5',1.5,cap),('e','Over/Under','Under 1.5',3,cap)])
    ident=SimpleNamespace(COUNTRY_LEAGUES={'x':{'y':'Test'}},canonical_history_team=lambda c,t:t,fixture_history_competition=lambda r:'Test',fixture_identity=lambda r:('X','cat','Y','tour'))
    p={'over15':.75,'home_win':.4,'away_win':.3,'double_1x':.7,'double_x2':.6,'_market':{'over15':{'Over 1.5':2/3,'Under 1.5':1/3},'1x2':{}},'_reasons':{}}
    model=SimpleNamespace(MODEL_VERSION=VERSION,resolve_team=lambda t:t,_load_prior_rows=lambda *args:([],{}),_analyse_at=lambda *args:[dict(event_id='e',status='modelled',home='A',away='B',competition='Test',probabilities=p)])
    rows=collect(con,model,ident,now,30,('m','i','a'))
    assert len(rows)==6 and sum(r[6] is not None for r in rows)==1 and not exists(con)
    insert(con,rows,now); assert con.execute('SELECT COUNT(*) FROM paper_predictions').fetchone()[0]==6
    assert collect(con,model,ident,now,30,('m','i','a'))==[]
    assert con.execute('SELECT * FROM predictions_log').fetchall()==[(1,)]
    assert price_snapshot(con,'e','Over/Under',('Over 1.5','Under 1.5'),now+timedelta(minutes=40),30)=={}
    try: insert(con,rows,now+timedelta(hours=4))
    except RuntimeError: pass
    else: raise AssertionError('Expired insertion accepted')
    con.close(); print('Paper synthetic tests passed: six markets, missing prices, exact de-vig, first observation, legacy preservation, freshness and kickoff guard.')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    g=parser.add_mutually_exclusive_group(); g.add_argument('--record',action='store_true'); g.add_argument('--results-preview',action='store_true'); g.add_argument('--self-test',action='store_true')
    args=parser.parse_args()
    if args.self_test: self_test(); return
    from src import model, fixture_identity as identity
    paths=[ROOT/'src'/n for n in ('model.py','fixture_identity.py','team_aliases.py')]
    hashes=tuple(sha256(p.read_bytes()).hexdigest() for p in paths)
    max_age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=max_age<=1440: raise ValueError('Invalid snapshot limit')
    mode='rw' if args.record else 'ro'
    con=sqlite3.connect(DB.resolve().as_uri()+'?mode='+mode,uri=True,timeout=15)
    try:
        con.execute('BEGIN IMMEDIATE' if args.record else 'BEGIN')
        now=datetime.now(timezone.utc)
        if args.results_preview: results_preview(con,identity,now); return
        print('Model:',model.MODEL_VERSION,'| source SHA256:',hashes)
        rows=collect(con,model,identity,now,max_age,hashes)
        print('New paper observations:',len(rows))
        print('Existing legacy logs:',con.execute('SELECT COUNT(*) FROM predictions_log').fetchone()[0])
        if tuple(sha256(p.read_bytes()).hexdigest() for p in paths)!=hashes: raise RuntimeError('Source changed during run')
        if args.record and rows:
            insert(con,rows,datetime.now(timezone.utc)); con.commit()
            print('RECORDED:',len(rows),'| no legacy log or production source changes.')
        elif args.record: print('Nothing new to record; no changes.')
        else: print('PREVIEW ONLY: no database or source changes.')
    finally: con.close()

if __name__=='__main__': main()
