"""Consolidated remaining-league research: download, backtest, review, provisional paper trials.
Data by football-charts.com (private research only; no redistribution).
Only writes data/league_research/remaining_leagues.db. Fixture review and trials open production DB read-only.
Python 3.12, standard library download; backtest reuses existing frozen scripts.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from hashlib import sha256
from itertools import groupby
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'league_research' / 'remaining_leagues.db'
BASE = 'https://api.football-charts.com/api/v1'
CREDIT = 'Data by football-charts.com'
# First nine: remaining roadmap. Following: other audited domestic senior leagues.
# Explicit country-scoped source-name variants, never fuzzy matching.
# Each entry: provider country, provider competition, fixture count, permitted country/name variants.
TARGETS = [
 ('Japan','J1 League',12,(),('J1 League',)),
 ('Germany','3. Liga',10,(),('3. Liga',)),
 ('Netherlands','Eerste Divisie',10,(),('Eerste Divisie',)),
 ('Saudi Arabia','Saudi Pro League',9,(),('Saudi Professional League','Saudi Pro League','Pro League')),
 ('Turkiye','1. Lig',9,('Turkey','Türkiye'),('1. Lig','1 Lig')),
 ('Romania','Superliga',8,(),('Liga 1','Superliga','Liga I','SuperLiga')),
 ('Belgium','Challenger Pro League',8,(),('Challenger Pro League',)),
 ('Switzerland','Super League',6,(),('Super League',)),
 ('Australia','A-League',6,(),('A-League','A-League Men')),
 ('Egypt','Egypt Second Division B',9,(),('Second Division B','Egypt Second Division B')),
 ('Egypt','2. Division A',9,(),('2. Division A','Second Division A')),
 ('Indonesia','Super League',9,(),('Super League','Liga 1')),
 ('Greece','Super League 2',7,(),('Super League 2',)),
 ('Israel','Premier League',7,(),('Premier League','Ligat ha-Al')),
 ('Saudi Arabia','Division 1',7,(),('Division 1','First Division','Yelo League')),
 ('Saudi Arabia','Second Division',7,(),('Second Division',)),
 ('South Africa','Premiership',7,(),('Premiership','Premier Soccer League')),
 ('Wales','Cymru Premier',7,(),('Cymru Premier','Premier League')),
 ('Egypt','Premier League',6,(),('Premier League',)),
 ('Hungary','NB I',6,(),('NB I','NB I.','OTP Bank Liga')),
 ('Northern Ireland','Premiership',6,(),('Premiership','NIFL Premiership')),
 ('South Africa','Championship',6,(),('Championship','First Division','National First Division')),
 ('Croatia','HNL',5,(),('HNL','1. HNL','Prva HNL')),
 ('Portugal','Liga Portugal 2',5,(),('Liga Portugal 2','Liga Portugal 2 SABSEG','Segunda Liga')),
 ('Switzerland','Challenge League',5,(),('Challenge League',)),
 ('Tunisia','Ligue 2',5,(),('Ligue 2',)),
 ('England Amateur','Northern Premier League Premier',4,('England',),('Northern Premier League Premier','Northern Premier League Premier Division')),
 ('England Amateur','Southern League Premier Central',4,('England',),('Southern League Premier Central',)),
 ('Iran','Azadegan League',4,(),('Azadegan League',)),
 ('Italy','Serie D, Group E',4,(),('Serie D, Group E','Serie D - Group E')),
 ('Azerbaijan','First Division',3,(),('First Division',)),
 ('Bahrain','First Division',3,(),('First Division',)),
 ('England Amateur','National League South',3,('England',),('National League South',)),
 ('India','Indian Super League',3,(),('Indian Super League','Super League')),
 ('Uganda','Premier League',3,(),('Premier League',)),
 ('Angola','Girabola',2,(),('Girabola',)),
 ('Azerbaijan','Premier League',2,(),('Premier League',)),
 ('England Amateur','Isthmian League, Pr. Div',2,('England',),('Isthmian League Premier Division',)),
 ('England Amateur','Southern League Premier South',2,('England',),('Southern League Premier South',)),
 ('Italy','Serie D, Group D',2,(),('Serie D, Group D','Serie D - Group D')),
 ('Italy','Serie D, Group G',2,(),('Serie D, Group G','Serie D - Group G')),
 ('Lebanon','Premier League',2,(),('Premier League',)),
 ('Poland','Ekstraklasa',2,(),('Ekstraklasa',)),
 ('Albania','Kategoria e Pare',1,(),('Kategoria e Pare','First Division')),
 ('Algeria','Ligue 1',1,(),('Ligue 1',)),
 ('Argentina','Primera Nacional',1,(),('Primera Nacional',)),
 ('Belgium','Nationale 1 ACFF',1,(),('Nationale 1 ACFF',)),
 ('Bosnia and Herzegovina','Premijer Liga',1,('Bosnia-Herzegovina',),('Premijer Liga','Premier League')),
 ('Colombia','Liga DIMAYOR',1,(),('Liga DIMAYOR','Primera A','Liga BetPlay')),
 ('Costa Rica','Primera Division',1,(),('Primera Division','Primera División')),
 ('Cyprus','1st Division',1,(),('1st Division','First Division')),
 ('England','England Isthmian League North Division',1,(),('Isthmian League North Division',)),
 ('Ethiopia','Premier League',1,(),('Premier League',)),
 ('India','IFL',1,(),('IFL','I-League','Indian Football League')),
 ('Italy','Serie D, Group A',1,(),('Serie D, Group A','Serie D - Group A')),
 ('Italy','Serie D, Group F',1,(),('Serie D, Group F','Serie D - Group F')),
 ('Jamaica','Premier League',1,(),('Premier League',)),
 ('Japan','Japan Football League',1,(),('Japan Football League',)),
 ('Kenya','Premier League',1,(),('Premier League',)),
 ('Mali','Ligue 1',1,(),('Ligue 1',)),
 ('Netherlands','Tweede Divisie',1,(),('Tweede Divisie',)),
 ('Norway','Eliteserien',1,(),('Eliteserien',)),
 ('Romania','Liga 2',1,(),('Liga 2','Liga II')),
 ('Rwanda','Premier League',1,(),('Premier League',)),
 ('Serbia','Prva Liga',1,(),('Prva Liga','First League')),
 ('USA','MLS',1,('United States','United States of America'),('MLS','Major League Soccer')),
]
SCHEMA = '''
CREATE TABLE IF NOT EXISTS catalog_snapshots(
 id INTEGER PRIMARY KEY, captured_at TEXT NOT NULL, sha TEXT NOT NULL, raw BLOB NOT NULL,
 UNIQUE(captured_at,sha));
CREATE TABLE IF NOT EXISTS snapshots(
 id INTEGER PRIMARY KEY, country TEXT NOT NULL, competition TEXT NOT NULL,
 league_key TEXT NOT NULL, season TEXT NOT NULL, cutoff TEXT NOT NULL, captured_at TEXT NOT NULL,
 catalog_id INTEGER NOT NULL REFERENCES catalog_snapshots(id), url TEXT NOT NULL,
 sha TEXT NOT NULL, raw BLOB NOT NULL, accepted INTEGER NOT NULL, excluded TEXT NOT NULL,
 UNIQUE(country,competition,league_key,season,cutoff,sha));
CREATE TABLE IF NOT EXISTS rows(
 snapshot_id INTEGER NOT NULL REFERENCES snapshots(id), match_id TEXT NOT NULL,
 day TEXT NOT NULL, kickoff TEXT, home TEXT NOT NULL, away TEXT NOT NULL,
 home_goals INTEGER NOT NULL, away_goals INTEGER NOT NULL,
 PRIMARY KEY(snapshot_id,match_id), UNIQUE(snapshot_id,day,home,away));
'''

def norm(s):
    return ' '.join(s.casefold().split()) if isinstance(s,str) else ''

def digest(b): return sha256(b).hexdigest()

def utcnow(): return datetime.now(timezone.utc)

def season_key(s):
    if not isinstance(s,str) or not re.fullmatch(r'\d{4}(?:-\d{4})?',s):
        raise ValueError('Unrecognised season label')
    y=int(s[:4]); end=int(s[-4:])
    if end not in (y,y+1): raise ValueError('Invalid season years')
    return y,end

def catalog_entries(raw):
    d=json.loads(raw)
    entries=d.get('leagues')
    if not isinstance(entries,list) or not entries: raise ValueError('No league catalogue')
    if 'count' in d and d['count']!=len(entries): raise ValueError('Catalogue count mismatch')
    keys=set()
    for e in entries:
        if not isinstance(e,dict): raise ValueError('Invalid catalogue row')
        k=e.get('league'); s=e.get('seasons')
        if not isinstance(k,str) or not re.fullmatch(r'[a-zA-Z0-9_-]+',k) or k in keys: raise ValueError('Invalid/duplicate catalogue key')
        if not all(isinstance(e.get(f),str) and e[f].strip() for f in ('country','name','type')): raise ValueError('Missing catalogue identity')
        if not isinstance(s,list) or len(set(s))!=len(s): raise ValueError('Invalid catalogue seasons')
        keys.add(k)
    return entries

def match_catalog(target, entries):
    c,n,_,cs,ns=target
    countries={norm(x) for x in (c,*cs)}; names={norm(x) for x in ns}
    matches=[e for e in entries if e['type']=='league' and norm(e['country']) in countries and norm(e['name']) in names]
    if len(matches)!=1: return None, 'not in catalogue' if not matches else 'ambiguous catalogue match'
    return matches[0], ''

def seasons_for(entry, cutoff, count):
    valid=[]
    for s in entry['seasons']:
        try: y,_=season_key(s)
        except ValueError: continue  # e.g. special transitional season, report below
        if y<=cutoff.year: valid.append(s)
    return sorted(valid,key=season_key,reverse=True)[:count]

def parse_results(raw, key, season, cutoff):
    d=json.loads(raw)
    if d.get('league')!=key or d.get('season')!=season: raise ValueError('Result league/season mismatch')
    ms=d.get('matches')
    if not isinstance(ms,list) or type(d.get('count')) is not int or d['count']!=len(ms): raise ValueError('Missing or inconsistent result count')
    if not ms: raise ValueError('Empty results')
    start,end=season_key(season); out=[]; skips=Counter(); ids=set(); identities=set()
    for m in ms:
        if not isinstance(m,dict): raise ValueError('Invalid match record')
        # Only league-stage regular-time results. Unknown phases and playoffs need review.
        if m.get('stage')!='league': skips['non-league/unknown stage']+=1; continue
        day=date.fromisoformat(m['date'])
        if day.isoformat()!=m['date'] or not start<=day.year<=end: raise ValueError('Result outside season')
        if day>=cutoff: skips['same-day/future']+=1; continue
        if m.get('status') not in (None,'FT','finished','Finished'): skips['status review']+=1; continue
        score=m.get('score')
        if not isinstance(score,str) or not re.fullmatch(r'\d{1,2}:\d{1,2}',score): raise ValueError('Invalid full-time score')
        hg,ag=map(int,score.split(':'))
        if max(hg,ag)>30: raise ValueError('Implausible score')
        h,a=m.get('homeTeam'),m.get('awayTeam')
        if not all(isinstance(x,str) and x.strip()==x and x for x in (h,a)) or norm(h)==norm(a): raise ValueError('Invalid team identity')
        mid=m.get('id')
        if type(mid) not in (int,str) or not str(mid).strip(): raise ValueError('Missing source match ID')
        mid=str(mid); ident=(day.isoformat(),h,a)
        if mid in ids or ident in identities: raise ValueError('Duplicate match ID or day/team identity')
        ids.add(mid); identities.add(ident)
        kickoff=m.get('kickoff_utc')
        if kickoff:
            dt=datetime.fromisoformat(kickoff.replace('Z','+00:00'))
            if dt.tzinfo is None or dt.astimezone(timezone.utc).date()!=day: raise ValueError('Kickoff/date mismatch')
            kickoff=dt.astimezone(timezone.utc).isoformat()
        else: kickoff=None
        out.append((mid,day.isoformat(),kickoff,h,a,hg,ag))
    if not out: raise ValueError('No eligible regular league results before cutoff')
    return sorted(out),dict(skips)

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None

class Limit(Exception): pass

class Client:
    def __init__(self,key):
        self.key=key; self.calls=0; self.limit=90 if key else 24; self.last=0
        self.opener=build_opener(NoRedirect())
    def get(self,path):
        if self.calls>=self.limit: raise Limit('Local request budget exhausted; resume later or use your own authorized key')
        delay=(1.2 if self.key else 3.2)-(time.monotonic()-self.last)
        if delay>0:time.sleep(delay)
        self.calls+=1; self.last=time.monotonic()
        headers={'Accept':'application/json','User-Agent':'LocalLeagueResearch/1.0 (private research)'}
        if self.key:headers['Authorization']='Bearer '+self.key
        try:
            with self.opener.open(Request(BASE+path,headers=headers),timeout=45) as r:
                raw=r.read(20*1024*1024+1)
        except HTTPError as e:
            if e.code in (401,429):raise Limit(f'HTTP {e.code}: access or rate limit; no retries') from None
            raise RuntimeError(f'HTTP {e.code}') from None
        except (URLError,TimeoutError):raise RuntimeError('Network request failed') from None
        if len(raw)>20*1024*1024:raise ValueError('Response exceeded size limit')
        return raw

def db_open(path,write=False):
    if write:
        path.parent.mkdir(parents=True,exist_ok=True)
        con=sqlite3.connect(path,timeout=20)
        con.execute('PRAGMA foreign_keys=ON');con.executescript(SCHEMA)
    else:
        con=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=20)
        con.execute('PRAGMA query_only=ON')
    return con

def save_catalog(con,raw,now):
    catalog_entries(raw)
    with con:
        con.execute('INSERT OR IGNORE INTO catalog_snapshots(captured_at,sha,raw) VALUES(?,?,?)',(now.isoformat(),digest(raw),raw))
        return con.execute('SELECT id FROM catalog_snapshots WHERE captured_at=? AND sha=?',(now.isoformat(),digest(raw))).fetchone()[0]

def save_results(con,target,entry,season,cutoff,catalog_id,raw,now):
    if cutoff>now.date():raise ValueError('Cutoff is in the future')
    key=entry['league']; rows,skips=parse_results(raw,key,season,cutoff)
    c,n=target[:2]; url=BASE+f'/leagues/{key}/results/?'+urlencode({'season':season})
    with con:
        existing=con.execute('SELECT id FROM snapshots WHERE country=? AND competition=? AND league_key=? AND season=? AND cutoff=? AND sha=?',(c,n,key,season,cutoff.isoformat(),digest(raw))).fetchone()
        if existing:return len(rows),skips
        sid=con.execute('INSERT INTO snapshots(country,competition,league_key,season,cutoff,captured_at,catalog_id,url,sha,raw,accepted,excluded) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(c,n,key,season,cutoff.isoformat(),now.isoformat(),catalog_id,url,digest(raw),raw,len(rows),json.dumps(skips,sort_keys=True))).lastrowid
        con.executemany('INSERT INTO rows VALUES(?,?,?,?,?,?,?,?)',[(sid,*r) for r in rows])
    return len(rows),skips

def verify_snapshot(con,row):
    sid,c,n,key,season,cut,captured,catid,url,hash_,raw,num,skip=row
    cutoff=date.fromisoformat(cut);stamp=datetime.fromisoformat(captured)
    if stamp.tzinfo is None or cutoff>stamp.astimezone(timezone.utc).date():raise ValueError('Invalid snapshot time')
    target=next((t for t in TARGETS if t[:2]==(c,n)),None)
    cat=con.execute('SELECT captured_at,sha,raw FROM catalog_snapshots WHERE id=?',(catid,)).fetchone()
    if target is None or not cat or digest(cat[2])!=cat[1] or datetime.fromisoformat(cat[0])>stamp or digest(raw)!=hash_:raise ValueError('Evidence fingerprint/identity mismatch')
    entry,_=match_catalog(target,catalog_entries(cat[2]))
    if not entry or entry['league']!=key or season not in entry['seasons'] or url!=BASE+f'/leagues/{key}/results/?'+urlencode({'season':season}):raise ValueError('Catalogue binding mismatch')
    parsed,skips=parse_results(raw,key,season,cutoff)
    stored=con.execute('SELECT match_id,day,kickoff,home,away,home_goals,away_goals FROM rows WHERE snapshot_id=? ORDER BY match_id',(sid,)).fetchall()
    if parsed!=stored or num!=len(parsed) or json.loads(skip)!=skips:raise ValueError('Stored rows differ from raw evidence')
    return parsed

def latest(con):
    # one latest snapshot per target + season; earlier raw snapshots remain immutable
    result=defaultdict(dict)
    for row in con.execute('SELECT * FROM snapshots ORDER BY cutoff DESC,id DESC'):
        target=row[1:3]; season=row[4]
        if season not in result[target]:result[target][season]=(row,verify_snapshot(con,row))
    return result

def download(con,cutoff,n_seasons,key):
    client=Client(key)
    raw=client.get('/leagues/'); entries=catalog_entries(raw)
    cid=save_catalog(con,raw,utcnow()); print(f'Catalogue: {len(entries)} competitions | {CREDIT}')
    print('Private research only; no raw data redistribution. Request budget:',client.limit)
    selected={}; used={}; problems=[]
    for t in TARGETS:
        e,reason=match_catalog(t,entries)
        if not e:
            print('UNAVAILABLE',t[0],t[1],'|',reason);continue
        selected[t[:2]]=e;used.setdefault(e['league'],[]).append(t[:2])
    stopped=False
    for t in TARGETS:
        ident=t[:2]; e=selected.get(ident)
        if not e:continue
        if len(used[e['league']])!=1:
            print('REVIEW duplicate source identity',ident);continue
        chosen=seasons_for(e,cutoff,n_seasons)
        if len(chosen)<n_seasons:print('SEASON GAP',ident,'| available:',e['seasons'])
        for s in chosen:
            if stopped:print('DEFERRED',*ident,s);continue
            previous=con.execute('SELECT * FROM snapshots WHERE country=? AND competition=? AND league_key=? AND season=? AND cutoff=? ORDER BY id DESC LIMIT 1',(*ident,e['league'],s,cutoff.isoformat())).fetchone()
            if previous:
                rows=verify_snapshot(con,previous)
                print('CACHED',*ident,s,len(rows));continue
            try:
                r=client.get(f'/leagues/{e["league"]}/results/?'+urlencode({'season':s}))
                count,skips=save_results(con,t,e,s,cutoff,cid,r,utcnow())
                print('STAGED',*ident,s,'|',count,'results | excluded',skips)
            except Limit as exc:
                print('STOP REQUESTS:',exc);stopped=True;problems.append((*ident,s,'deferred'))
            except Exception as exc:
                print('FAILED',*ident,s,'|',str(exc));problems.append((*ident,s,'failed'))
    print('Requests used:',client.calls,'| failed/deferred attempts:',len(problems))
    return stopped or bool(problems)

def report(con):
    if con.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Research DB integrity failure')
    data=latest(con); seen=0; total=0
    last_catalog=con.execute('SELECT sha,raw FROM catalog_snapshots ORDER BY id DESC LIMIT 1').fetchone()
    if last_catalog:
        if digest(last_catalog[1])!=last_catalog[0]:raise ValueError('Catalogue fingerprint mismatch')
        entries=catalog_entries(last_catalog[1])
    else:entries=[]
    print('\nREMAINING LEAGUE RESEARCH |',CREDIT)
    for t in TARGETS:
        ident=t[:2]; seasons=data.get(ident,{})
        if not seasons:
            _,reason=match_catalog(t,entries)
            print('NOT STAGED',*ident,'|',reason or 'available but not downloaded');continue
        seen+=1;count=sum(len(v[1]) for v in seasons.values());total+=count
        print('STAGED',*ident,'|',count,'rows |',', '.join(f'{s}: {len(rs)} (cutoff {r[5]})' for s,(r,rs) in sorted(seasons.items(),key=lambda x:season_key(x[0]))))
        teams=sorted({name for _,rs in seasons.values() for r in rs for name in (r[3],r[4])})
        print('  teams:',len(teams),'|',', '.join(teams))
    print('Competitions staged:',seen,'/',len(TARGETS),'| normalized result observations:',total)
    print('Roadmap leagues with at least two staged seasons:',sum(len(data.get(t[:2],{}))>=2 for t in TARGETS[:9]),'/ 9')
    print('Counts are source records; cross-season overlaps, identities and completeness must be reviewed before use.')
    print('Research DB integrity: ok | evidence hashes and normalized rows verified.')
    print('No production import, model change, prediction recording or booking.')
    return data

def backtest(con, *, data=None, selected=None, verbose=True):
    # Reuse the frozen comparison implementation. No production database connection.
    import research_challenger_check as check
    import research_models_v3 as research
    import backtest_poisson_v1 as v1
    from src import model
    for path,want in check.HASHES.items():
        if digest((ROOT/path).read_bytes())!=want:raise ValueError('Frozen research source changed: '+path)
    if model.MODEL_VERSION!='hybrid_v2':raise ValueError('Unexpected production model')
    data=latest(con) if data is None else data
    report={}
    emit=print if verbose else (lambda *args,**kwargs:None)
    emit('EXPLORATORY TRANSFER BACKTEST | league baseline / hybrid_v2 / challenger')
    emit('Oldest available season is training; later seasons are chronological evaluation. No model promotion.')
    for t in TARGETS:
        ident=t[:2]; ss=data.get(ident,{})
        if selected is not None and ident not in selected:continue
        if len(ss)<2:continue
        chronological=sorted(ss,key=season_key); train=chronological[0]
        hist=model._HybridHistory(); dyn=research.Dynamic(); rows=[]; ids=set(); datesets=set(); invalid=False
        for s in chronological:
            r,results=ss[s]
            for mid,ds,k,h,a,hg,ag in results:
                if mid in ids or (ds,h,a) in datesets:
                    invalid=True;break
                ids.add(mid);datesets.add((ds,h,a));rows.append((date.fromisoformat(ds),s,h,a,hg,ag))
            if invalid:break
        if invalid:
            emit('SKIP cross-season overlap',*ident);continue
        train_days=[r[0] for r in rows if r[1]==train];eval_days=[r[0] for r in rows if r[1]!=train]
        if not train_days or not eval_days or max(train_days)>=min(eval_days):
            emit('SKIP overlapping season periods',*ident);continue
        scores={n:v1.Evaluation() for n in ('league','hybrid_v2','challenger')}
        for day,g in groupby(sorted(rows),key=lambda x:x[0]):
            batch=list(g)
            for _,s,h,a,hg,ag in batch:
                if s==train:continue
                for e in scores.values():e.target+=1
                p=check.predict(hist,dyn,h,a,model)
                if p is None:continue
                baseline,challenger,league=p; y=v1.outcomes(hg,ag)
                if baseline[0]!=challenger[0]:raise ValueError('O15 parity failure')
                for name,pred in zip(scores,(league,baseline,challenger)):scores[name].add(pred,league,y)
            for _,s,h,a,hg,ag in batch:hist.add(h,a,hg,ag)
            dyn.update_day([(d,ident[0]+' | '+ident[1],h,a,hg,ag) for d,s,h,a,hg,ag in batch])
        emit('\n',*ident,'| train',train,'| eval',','.join(chronological[1:]))
        for name,e in scores.items():
            if not e.n:emit(name,'0/',e.target,'N/A');continue
            if (e.n,e.target)!=(scores['hybrid_v2'].n,scores['hybrid_v2'].target):raise ValueError('Sample mismatch')
            emit(f'{name:12} {e.n}/{e.target} O15 Brier {e.model[0].brier():.6f} log loss {e.model[0].logloss():.6f} | 1X2 Brier {e.multi_sq/e.n:.6f} log loss {e.multi_loss/e.n:.6f} acc {e.multi_hits/e.n:.2%}')
        if scores['hybrid_v2'].n:
            if any((e.n,e.target)!=(scores['hybrid_v2'].n,scores['hybrid_v2'].target) for e in scores.values()):raise ValueError('Sample mismatch')
            report[ident]={'models':{name:{'n':e.n,'target':e.target,'over15_brier':e.model[0].brier(),
                         'over15_logloss':e.model[0].logloss(),'1x2_brier':e.multi_sq/e.n,
                         '1x2_logloss':e.multi_loss/e.n} for name,e in scores.items()},
                         'train':train,'eval':chronological[1:]}
    emit('Retrospective only; no bookmaker comparison, alias approval or deployment.')
    return report

def self_test():
    target=TARGETS[1]; cut=date(2026,12,15); now=datetime(2026,12,15,10,tzinfo=timezone.utc)
    e={'league':'germany3','name':'3. Liga','country':'Germany','type':'league','seasons':['2026-2027','2025-2026']}
    cat=json.dumps({'leagues':[e],'count':1}).encode(); m={'id':1,'date':'2026-08-02','kickoff_utc':'2026-08-02T13:00:00Z','homeTeam':'A','awayTeam':'B','score':'2:1','stage':'league'}
    def blob(matches,**kw):return json.dumps({'league':'germany3','season':'2026-2027','matches':matches,'count':len(matches),**kw}).encode()
    valid=blob([m,{**m,'id':2,'date':'2026-12-15','kickoff_utc':None},{**m,'id':3,'stage':'playoff'}])
    assert parse_results(valid,'germany3','2026-2027',cut)[1]=={'same-day/future':1,'non-league/unknown stage':1}
    assert match_catalog(target,catalog_entries(cat))[0]==e
    assert match_catalog(target,[{**e,'country':'Austria'}])[0] is None
    assert match_catalog(target,[e,{**e,'league':'dup'}])[0] is None
    for bad in [blob([m,m]),blob([{**m,'score':'-1:0'}]),blob([{**m,'kickoff_utc':'2026-08-03T13:00:00Z'}]),blob([m],league='wrong')]:
        try:parse_results(bad,'germany3','2026-2027',cut)
        except ValueError:pass
        else:raise AssertionError('Invalid results accepted')
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'trial.db'
        with closing(db_open(path,True)) as con:
            cid=save_catalog(con,cat,now)
            save_results(con,target,e,'2026-2027',cut,cid,valid,now)
            save_results(con,target,e,'2026-2027',cut,cid,valid,now)
            assert con.execute('SELECT COUNT(*) FROM snapshots').fetchone()==(1,)
            assert len(latest(con)[target[:2]]['2026-2027'][1])==1
        before=digest(path.read_bytes())
        with closing(db_open(path)) as con:assert latest(con)
        assert digest(path.read_bytes())==before
        with closing(db_open(path,True)) as con:
            with con:con.execute('UPDATE rows SET home_goals=9')
            try:latest(con)
            except ValueError:pass
            else:raise AssertionError('Tampered normalized row accepted')
    print('Tests passed: exact catalogue identity, duplicate/ambiguous rejection, season and cutoff, score and phase checks, resumable storage, raw evidence and row integrity, read-only report.')

# Exact provider identifiers from the user's December 15 coverage audit.
PROVIDER_IDS = {
 ('Japan','J1 League'):('52','196'),
 ('Germany','3. Liga'):('30','491'),
 ('Netherlands','Eerste Divisie'):('35','131'),
 ('Saudi Arabia','Saudi Pro League'):('310','955'),
 ('Turkiye','1. Lig'):('46','98'),
 ('Romania','Superliga'):('77','152'),
 ('Belgium','Challenger Pro League'):('33','9'),
 ('Switzerland','Super League'):('25','215'),
 ('Australia','A-League'):('34','136'),
 ('Greece','Super League 2'):('67','186'),
 ('Saudi Arabia','Division 1'):('310','2298'),
 ('Egypt','Premier League'):('305','808'),
 ('Hungary','NB I'):('11','187'),
 ('Portugal','Liga Portugal 2'):('44','239'),
 ('Switzerland','Challenge League'):('25','216'),
 ('England Amateur','National League South'):('252','174'),
 ('Azerbaijan','Premier League'):('297','709'),
 ('Poland','Ekstraklasa'):('47','202'),
 ('Algeria','Ligue 1'):('304','841'),
 ('Netherlands','Tweede Divisie'):('35','26278'),
 ('Norway','Eliteserien'):('5','20'),
 ('USA','MLS'):('26','242'),
}

# Explicit PROPOSALS from the user's December 15 audit. Not approved identities.
# No normalization, fuzzy matching, automatic writes, or cross-division alias reuse.
ALIAS_PROPOSALS = {('Australia', 'A-League'): {'Adelaide United FC': 'Adelaide United',
                             'Brisbane Roar FC': 'Brisbane Roar',
                             'Melbourne City FC': 'Melbourne City',
                             'Melbourne Victory FC': 'Melbourne Victory',
                             'Newcastle United Jets': 'Newcastle Jets',
                             'Perth Glory FC': 'Perth Glory',
                             'Wellington Phoenix FC': 'Wellington Phoenix',
                             'Western Sydney Wanderers': 'WS Wanderers'},
 ('Azerbaijan', 'Premier League'): {'FK Kapaz': 'Kapaz',
                                    'Sabah Masazir': 'Sabah FC',
                                    'Sumgayit FK': 'Sumqayit'},
 ('Belgium', 'Challenger Pro League'): {'Club NXT': 'Club Brugge KV U23',
                                        'FCV Dender EH': 'Dender',
                                        'Jeugd KAA Gent B': 'Gent U23',
                                        'Jong KRC Genk': 'Genk U23',
                                        'K Beerschot VA': 'Beerschot VA',
                                        'KAS Eupen': 'Eupen',
                                        'KSC Lokeren Temse': 'Sporting Lokeren',
                                        'Koninklijke Lierse Sportkring': 'K. Lierse S.K.',
                                        'Patro Eisden Maasmechelen': 'Patro Eisden',
                                        'RFC Seraing': 'Seraing',
                                        'RSC Anderlecht Futures': 'Anderlecht U23',
                                        'Royal Excelsior Virton': 'Virton',
                                        'Royal Francs Borains': 'Francs Borains',
                                        'Sporting Hasselt': 'Hasselt'},
 ('Egypt', 'Premier League'): {'Abo Qair Semads': 'Abu Qir Semad',
                               'National Bank of Egypt SC': 'National Bank Egypt',
                               'Al Ittihad Alexandria Club': 'Al Ittihad',
                               'Al Mokawloon Al Arab': 'Arab Contractors',
                               'Al-Masry': 'Al Masry',
                               'El Qanah FC': 'Al Qanah',
                               'Modern Sport FC': 'Modern Sport',
                               'Talaea El Gaish': 'El Gaish',
                               'Wadi Degla SC': 'Wadi Degla'},
 ('England Amateur', 'National League South'): {'Braintree Town FC': 'Braintree',
                                                'Chelmsford City': 'Chelmsford',
                                                'Chesham United': 'Chesham',
                                                'Dagenham and Redbridge FC': 'Dag & Red',
                                                'Ebbsfleet United FC': 'Ebbsfleet',
                                                'Farnborough FC': 'Farnborough',
                                                'Farnham Town': 'Farnham',
                                                'Folkestone Invicta': 'Folkestone',
                                                'Hampton & Richmond Borough': 'Hampton & Richmond',
                                                'Hemel Hempstead Town': 'Hemel Hempstead',
                                                'Maidenhead United FC': 'Maidenhead',
                                                'Maidstone United FC': 'Maidstone',
                                                'Slough Town': 'Slough',
                                                'Tonbridge Angels': 'Tonbridge',
                                                'Truro City': 'Truro',
                                                'Walton and Hersham FC': 'Walton & Hersham',
                                                'Billericay Town': 'Billericay',
                                                'Dorking Wanderers': 'Dorking',
                                                'Dover Athletic FC': 'Dover',
                                                'Salisbury FC': 'Salisbury',
                                                'Torquay United': 'Torquay'},
 ('Germany', '3. Liga'): {'1. FC Saarbrucken': 'Saarbrucken',
                          'FC Ingolstadt 04': 'Ingolstadt',
                          'FC Viktoria Cologne': 'Viktoria Koln',
                          'FC Wurzburger Kickers': 'Wurzburger Kickers',
                          'Fortuna Cologne': 'Fortuna Koln',
                          'Jahn Regensburg': 'Regensburg',
                          'MSV Duisburg': 'Duisburg',
                          'Rot-Weiss Essen': 'RW Essen',
                          'SC Preussen 06 Munster': 'Preussen Munster',
                          'SC Verl': 'Verl',
                          'SG Sonnenhof Grossaspach': 'Grossaspach',
                          'SV Meppen 1912': 'Meppen',
                          'SV Waldhof Mannheim 07': 'Mannheim',
                          'SV Wehen Wiesbaden': 'Wehen',
                          'TSG Hoffenheim II': 'Hoffenheim II',
                          'VfB Stuttgart II': 'Stuttgart II'},
 ('Greece', 'Super League 2'): {'AE Larissa FC': 'AEL Larissa',
                                'APS Zakynthos': 'Zakynthos',
                                'Anagennisi Karditsas 1904': 'Karditsa',
                                'GS Marko': 'Marko',
                                'Kallithea FC': 'Athens Kallithea',
                                'Nestos Chrysoupoli FC': 'Chrisoupolis',
                                'Niki Volou 1924 PAE': 'Niki Volos',
                                'PAOK Thessaloniki B': 'PAOK B',
                                'Panionios Athens': 'Panionios',
                                'Panserraikos FC': 'Panserraikos',
                                'Panthrakikos FC Komotini': 'Panthrakikos'},
 ('Hungary', 'NB I'): {'Budapest Honved FC': 'Honved',
                       'Debreceni VSC': 'Debrecen',
                       'Ferencvarosi Budapest': 'Ferencvaros',
                       'Kisvarda FC': 'Kisvarda',
                       'Nyiregyhaza Spartacus FC': 'Nyiregyhaza',
                       'Paksi FC': 'Paks',
                       'Puskas Akademia FC Felcsut': 'Puskas Academy',
                       'Ujpest FC Budapest': 'Ujpest',
                       'Vasas FC': 'Vasas',
                       'WKW ETO FC Gyor': 'Gyor',
                       'Zalaegerszeg TE': 'Zalaegerszegi'},
 ('Japan', 'J1 League'): {'Fagiano Okayama': 'Okayama',
                          'JEF United Chiba': 'Chiba',
                          'Kyoto Sanga FC': 'Kyoto',
                          'Machida Zelvia': 'Machida',
                          'Mito Hollyhock': 'Mito',
                          'Tokyo Verdy': 'Verdy',
                          'Urawa Red Diamonds': 'Urawa Reds',
                          'Yokohama F Marinos': 'Yokohama F. Marinos'},
 ('Netherlands', 'Eerste Divisie'): {'Almere City FC': 'Almere City',
                                     'FC Den Bosch': 'Den Bosch',
                                     'FC Dordrecht': 'Dordrecht',
                                     'FC Eindhoven': 'Eindhoven FC',
                                     'Helmond Sport': 'Helmond',
                                     'Heracles Almelo': 'Heracles',
                                     'Jong AZ Alkmaar': 'Jong AZ',
                                     'Jong Ajax Amsterdam': 'Jong Ajax',
                                     'Jong FC Utrecht': 'Jong Utrecht',
                                     'Jong PSV Eindhoven': 'Jong PSV',
                                     'MVV Maastricht': 'Maastricht',
                                     'RKC Waalwijk': 'Waalwijk',
                                     'Roda JC Kerkrade': 'Roda',
                                     'TOP Oss': 'Oss',
                                     'VVV Venlo': 'Venlo',
                                     'Vitesse Arnhem': 'Vitesse'},
 ('Netherlands', 'Tweede Divisie'): {'HHC Hardenberg': 'Hardenberg', 'VV Katwijk': 'Katwijk'},
 ('Poland', 'Ekstraklasa'): {'Jagiellonia Bialystok': 'Jagiellonia', 'KKS Lech Poznan': 'Lech Poznan'},
 ('Portugal', 'Liga Portugal 2'): {'FC Felgueiras 1932': 'Felgueiras',
                                   'Sporting Lisbon B': 'Sporting CP B',
                                   'UD Leiria': 'Leiria',
                                   'Academica de Coimbra': 'Academica',
                                   'Amarante FC': 'Amarante',
                                   'CD Feirense': 'Feirense',
                                   'FC Penafiel': 'Penafiel',
                                   'FC Vizela': 'Vizela',
                                   'GD Chaves': 'Chaves',
                                   'Leixoes SC': 'Leixoes',
                                   'SCU Torreense': 'Torreense'},
 ('Romania', 'Superliga'): {'ACS Champions FC Arges': 'FC Arges',
                            'ACS Sepsi OSK Sfantu Gheorghe': 'Sepsi Sf. Gheorghe',
                            'AFK Csikszereda Miercurea Ciuc': 'Csikszereda M. Ciuc',
                            'ASC Otelul Galati': 'Otelul',
                            'CS Universitatea Craiova': 'Univ. Craiova',
                            'FC Corvinul Hunedoara 1921': 'Corvinul',
                            'FC Dinamo Bucuresti 1948': 'Dinamo Bucuresti',
                            'FC Farul Constanta': 'Farul Constanta',
                            'FC Petrolul Ploiesti': 'Petrolul',
                            'FC Universitatea Cluj': 'U. Cluj',
                            'FC Uta Arad': 'UTA Arad',
                            'Fotbal Club FCSB': 'FCSB',
                            'Rapid Bucuresti 1923': 'FC Rapid Bucuresti',
                            'SC FC Voluntari': 'FC Voluntari'},
 ('Saudi Arabia', 'Division 1'): {'AL Anwar': 'Al Anwar',
                                  'AL Jandal': 'Al Jandal',
                                  'AL Jeel': 'Al Jeel',
                                  'AL Ula': 'Al Ula',
                                  'Al-Adalah': 'Al Adalah',
                                  'Al-Jabalain': 'Al Jabalain',
                                  'Al-Okhdood Club': 'Al Okhdood',
                                  'Al-Orobah': 'Al Orubah',
                                  'Al-Wehda FC': 'Al Wehda',
                                  'Hajer FC': 'Hajer'},
 ('Saudi Arabia', 'Saudi Pro League'): {'Abha Club': 'Abha',
                                        'Al Ahli Saudi FC': 'Al Ahli SC',
                                        'Al Hilal SFC': 'Al Hilal',
                                        'Al Nassr Club': 'Al Nassr',
                                        'Al-Ettifaq FC': 'Al Ettifaq',
                                        'Al-Faisaly FC': 'Al Faisaly',
                                        'Al-Fateh SC': 'Al Fateh',
                                        'Al-Fayha FC': 'Al Fayha',
                                        'Al-Ittihad Club': 'Al Ittihad',
                                        'Al-Khaleej Club': 'Al Khaleej',
                                        'Al-Kholood': 'Al Kholood',
                                        'Al-Riyadh SC': 'Al Riyadh',
                                        'Al-Shabab FC (SA)': 'Al Shabab',
                                        'Al-Taawoun FC': 'Al Taawon',
                                        'Diriyah Club': 'Al Diriyah'},
 ('Switzerland', 'Challenge League'): {'Etoile Carouge FC': 'Etoile-Carouge',
                                       'FC Aarau': 'Aarau',
                                       'FC Rapperswil-Jona': 'Rapperswil-Jona',
                                       'FC Stade Nyonnais': 'Stade Nyonnais',
                                       'FC Wil 1900': 'Wil',
                                       'FC Winterthur': 'Winterthur',
                                       'Neuchatel Xamax': 'Xamax',
                                       'SC Kriens': 'Kriens',
                                       'Stade Lausanne Ouchy': 'Lausanne Ouchy',
                                       'Yverdon-Sport': 'Yverdon'},
 ('Switzerland', 'Super League'): {'FC Luzern': 'Luzern',
                                   'FC Sion': 'Sion',
                                   'FC St. Gallen 1879': 'St. Gallen',
                                   'FC Thun': 'Thun',
                                   'FC Vaduz': 'Vaduz',
                                   'FC Zurich': 'Zurich',
                                   'Grasshopper Club Zurich': 'Grasshoppers',
                                   'Lausanne-Sport': 'Lausanne',
                                   'Servette Geneva': 'Servette',
                                   'Young Boys Bern': 'Young Boys'},
 ('Turkiye', '1. Lig'): {'Ankara Keciorengucu': 'Keciorengucu',
                         'Bodrum FK': 'Bodrumspor',
                         'Esenler Erokspor': 'Erokspor',
                         'Fatih Karagumruk Istanbul': 'Karagumruk',
                         'Mardin 1969 Spor': 'Mardin 1969',
                         'Sariyer SK': 'Sariyer',
                         'Van Spor FK': 'Vanspor FK'},
 ('USA', 'MLS'): {'Vancouver Whitecaps FC': 'Vancouver Whitecaps'}}

# Ambiguous or absent names deliberately withheld, even if a later snapshot
# happens to contain an exact string. Independent review is needed.
ALIAS_HOLD = {
 ('Egypt','Premier League'): {'Al Sharqiya Enppi'},
 ('Germany','3. Liga'): {'Fortuna D'},
 ('Greece','Super League 2'): {'Pas Pyrgos'},
 ('Norway','Eliteserien'): {'Kongsvinger IL Toppfotball'},
 ('Portugal','Liga Portugal 2'): {'AVS Futebol SAD'},
}

def proposed_name(target, raw, counts):
    if raw in ALIAS_HOLD.get(target,set()):return None
    candidate=ALIAS_PROPOSALS.get(target,{}).get(raw,raw)
    # Reject ambiguity if a distinct exact historical spelling also exists.
    if candidate!=raw and raw in counts:return None
    return candidate if counts.get(candidate,0)>0 else None

def identity_review(data, production, identity, now, age, min_matches, proposals=False):
    """Read-only proposed identity check; exact spelling only, no approvals."""
    groups=defaultdict(list); mismatches=[]; stats=Counter(); seen=set()
    for eid,h,a,raw,k,updated in production.execute('''SELECT event_id,home_team,away_team,raw_json,kickoff_utc,updated_at FROM fixtures
        WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?) ORDER BY event_id''',
        (now.isoformat(),now.isoformat(),f'-{age} minutes',now.isoformat())):
        country,cat,tour,tid=identity.fixture_identity(raw)
        target=(country,tour)
        if target not in data:continue
        expected=PROVIDER_IDS.get(target)
        if expected is None or (cat,tid)!=('sr:category:'+expected[0],'sr:tournament:'+expected[1]):
            mismatches.append((target,eid,cat,tid));stats['provider identity review']+=1;continue
        if not eid or eid in seen:raise ValueError('Duplicate or missing provider fixture ID')
        seen.add(eid);groups[target].append((eid,h,a,k))
    print('BULK IDENTITY REVIEW | UTC:',now.isoformat(),'| snapshot age limit:',age,'minutes')
    print('Exact names are candidates, NOT independently verified team identities. No fuzzy aliases approved.')
    if proposals:print('PROPOSED ALIAS REVIEW | exact competition-scoped proposals only | no approvals or writes')
    for target,ss in sorted(data.items()):
        fixtures=groups[target];stats['fresh staged-league fixtures']+=len(fixtures)
        counts=Counter(); ids=set(); dates=set(); overlap=False
        for season,(snap,rows) in ss.items():
            for mid,day,_,h,a,hg,ag in rows:
                if mid in ids or (day,h,a) in dates:overlap=True;continue
                ids.add(mid);dates.add((day,h,a))
                if day<now.date().isoformat():counts.update((h,a))
        cutoffs=sorted({snap[5] for snap,_ in ss.values()})
        periods=[(min(r[1] for r in rows),max(r[1] for r in rows)) for _,rows in ss.values() if rows]
        periods.sort()
        period_overlap=any(a[1]>=b[0] for a,b in zip(periods,periods[1:]))
        print('\n',*target,'| fresh fixtures:',len(fixtures),'| seasons:',len(ss),'| cutoffs:',','.join(cutoffs),'| overlap:',overlap)
        print('  Historical names/counts:', ' | '.join(f'{n} ({v})' for n,v in sorted(counts.items())))
        if not fixtures:continue
        for eid,h,a,k in fixtures:
            if proposals:
                ch,ca=(proposed_name(target,n,counts) for n in (h,a))
                nh,na=counts[ch],counts[ca]
                if overlap or period_overlap:reason='history overlap review'
                elif len(ss)<2:reason='season gap review'
                elif len(periods)!=len(ss):reason='empty season review'
                elif any(c!=now.date().isoformat() for c in cutoffs):reason='history cutoff review'
                elif not ch or not ca or ch==ca:reason='unresolved identity review'
                elif min(nh,na)<min_matches:reason='insufficient proposed history'
                else:reason='proposed history gate only'
                stats[reason]+=1
                print(f'  {eid} | {h} -> {ch or "UNRESOLVED"} ({nh}) vs {a} -> {ca or "UNRESOLVED"} ({na}) | {k} | {reason}')
                continue
            nh,na=counts[h],counts[a]
            if overlap:reason='history overlap review' 
            elif len(ss)<2:reason='season gap review'
            elif not nh or not na:reason='team alias review'
            elif min(nh,na)<min_matches:reason='insufficient exact-name history'
            else:reason='exact-name history gate only'
            stats[reason]+=1
            print(f'  {eid} | {h} ({nh}) vs {a} ({na}) | {k} | {reason}')
        if proposals:
            print('  Unresolved provider names:', ' | '.join(sorted({n for _,h,a,_ in fixtures for n in (h,a) if proposed_name(target,n,counts) is None})) or 'none')
        else:print('  Provider names requiring identity review:', ' | '.join(sorted({n for _,h,a,_ in fixtures for n in (h,a) if n not in counts})) or 'none')
    for target,eid,cat,tid in mismatches:print('PROVIDER ID REVIEW',*target,eid,cat,tid)
    print('\nCounts:',dict(stats))
    print('Research only. No source completeness, official identity or production approval implied. No writes to either database.')
    return stats

def run_identity_review(con, proposals=False):
    from src import fixture_identity as identity, model
    if model.MODEL_VERSION!='hybrid_v2':raise ValueError('Expected production Hybrid V2')
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=age<=1440:raise ValueError('Invalid snapshot age')
    if con.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Research DB integrity failure')
    con.execute('BEGIN')
    data=latest(con)
    path=ROOT/'data'/'real_football.db'
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as prod:
        prod.execute('PRAGMA query_only=ON');prod.execute('BEGIN')
        return identity_review(data,prod,identity,utcnow(),age,model.MIN_HISTORY_MATCHES,proposals)

def identity_tests():
    from types import SimpleNamespace
    now=datetime(2026,12,15,12,tzinfo=timezone.utc)
    snap=[None]*6;snap[5]='2026-12-15'
    target=('Germany','3. Liga')
    data={target:{'2025-2026':(snap,[('old'+str(i),f'2026-05-{i+1:02}',None,'A','B',1,0) for i in range(5)]),'2026-2027':(snap,[('new','2026-08-01',None,'A','B',0,1)])}}
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'prod.db'
        with closing(sqlite3.connect(path)) as c:
            c.execute('CREATE TABLE fixtures(event_id,home_team,away_team,raw_json,kickoff_utc,updated_at,status)')
            good=json.dumps(['Germany','sr:category:30','3. Liga','sr:tournament:491'])
            bad=json.dumps(['Germany','sr:category:30','3. Liga','sr:tournament:999'])
            for eid,h,raw,k,u in [('good','A',good,'2026-12-16T12:00:00+00:00',now.isoformat()),('alias','Other',good,'2026-12-16T12:00:00+00:00',now.isoformat()),('wrong','A',bad,'2026-12-16T12:00:00+00:00',now.isoformat()),('past','A',good,'2026-12-14T12:00:00+00:00',now.isoformat()),('stale','A',good,'2026-12-16T12:00:00+00:00','2026-12-15T10:00:00+00:00')]:
                c.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?)',(eid,h,'B',raw,k,u,'not start'))
            c.commit()
        before=digest(path.read_bytes())
        import io
        from contextlib import redirect_stdout
        with closing(db_open(path)) as c,redirect_stdout(io.StringIO()):
            stats=identity_review(data,c,SimpleNamespace(fixture_identity=lambda raw:tuple(json.loads(raw))),now,30,5)
        assert stats=={'provider identity review':1,'fresh staged-league fixtures':2,'exact-name history gate only':1,'team alias review':1},stats
        assert digest(path.read_bytes())==before
    print('Identity tests passed: exact country/tournament, alias review, stale/past exclusion, read-only production DB.')


def proposal_tests():
    from types import SimpleNamespace
    from contextlib import redirect_stdout
    import io
    target=('Germany','3. Liga'); other=('Netherlands','Eerste Divisie')
    assert sum(map(len,ALIAS_PROPOSALS.values()))==199
    assert all(k in PROVIDER_IDS and len(set(v.values()))==len(v) for k,v in ALIAS_PROPOSALS.items())
    counts=Counter({'Duisburg':6,'RW Essen':6,'Dusseldorf':6,'Fortuna D':6,'MSV Duisburg':0})
    counts.pop('MSV Duisburg')
    assert proposed_name(target,'MSV Duisburg',counts)=='Duisburg'
    assert proposed_name(other,'MSV Duisburg',counts) is None
    assert proposed_name(target,'Fortuna D',counts) is None
    assert proposed_name(target,'MSV Duisburg',Counter({'Duisburg':6,'MSV Duisburg':6})) is None
    assert proposed_name(target,'TSG Hoffenheim II',Counter({'Hoffenheim':6})) is None
    # December 15 evening candidates: scope, exact target and reserve safety.
    english=('England Amateur','National League South')
    egypt=('Egypt','Premier League')
    portugal=('Portugal','Liga Portugal 2')
    assert proposed_name(english,'Dagenham and Redbridge FC',Counter({'Dag & Red':67}))=='Dag & Red'
    assert proposed_name(egypt,'Abo Qair Semads',Counter({'Abu Qir Semad':10}))=='Abu Qir Semad'
    assert proposed_name(portugal,'Sporting Lisbon B',Counter({'Sporting CP B':48}))=='Sporting CP B'
    assert proposed_name(portugal,'Sporting Lisbon B',Counter({'Sporting CP':48})) is None
    assert proposed_name(egypt,'Al Sharqiya Enppi',Counter({'Enppi':36})) is None
    assert proposed_name(portugal,'AVS Futebol SAD',Counter({'AFS':14})) is None
    assert proposed_name(egypt,'Farnborough FC',Counter({'Farnborough':67})) is None
    now=datetime(2026,12,15,12,tzinfo=timezone.utc)
    snap=[None]*6;snap[5]='2026-12-15'
    data={target:{'2025-2026':(snap,[('old'+str(i),f'2026-05-{i+1:02}',None,'Duisburg','RW Essen',1,0) for i in range(5)]),'2026-2027':(snap,[('new','2026-08-01',None,'Duisburg','RW Essen',0,1)])}}
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'prod.db'
        with closing(sqlite3.connect(path)) as c:
            c.execute('CREATE TABLE fixtures(event_id,home_team,away_team,raw_json,kickoff_utc,updated_at,status)')
            raw=json.dumps(['Germany','sr:category:30','3. Liga','sr:tournament:491'])
            for eid,h in [('mapped','MSV Duisburg'),('held','Fortuna D'),('unknown','Other')]:
                c.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?)',(eid,h,'Rot-Weiss Essen',raw,'2026-12-16T12:00:00+00:00',now.isoformat(),'not start'))
            c.commit()
        before=digest(path.read_bytes())
        with closing(db_open(path)) as c,redirect_stdout(io.StringIO()):
            identity=SimpleNamespace(fixture_identity=lambda raw:tuple(json.loads(raw)))
            stats=identity_review(data,c,identity,now,30,5,True)
            assert stats=={'fresh staged-league fixtures':3,'proposed history gate only':1,'unresolved identity review':2},stats
            assert identity_review(data,c,identity,now.replace(day=16,hour=0),1440,5,True)['history cutoff review']==3
        assert digest(path.read_bytes())==before
    print('Alias proposal tests passed: exact scope, withheld names, ambiguity, reserve separation, cutoff, read-only database.')


# Provisional prospective research only. Model definitions are frozen; tables
# are in the existing research DB, never in the production database.
TRIAL_MODELS=('league','hybrid_v2','challenger_v3')
TRIAL_MARKETS=('over15','home_win','draw','away_win','double_1x','double_x2')
TRIAL_TABLE='bulk_trial_forecasts'
TRIAL_SCHEMA="""CREATE TABLE IF NOT EXISTS bulk_trial_forecasts(
 event_id TEXT PRIMARY KEY NOT NULL,
 payload TEXT NOT NULL,
 payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64)
)"""
TRIAL_FROZEN={
 'research_challenger_check.py':'0696b0c8c1dddc9fd8b276a336a010af11a18499604fb04505d22ead98de7a1b',
 'research_models_v3.py':'09ff6a6d10614697115ffdff217194a5f650b13e7c94486f1a199b70032aec87',
 'backtest_poisson_v1.py':'9b7d35c2bc94a89ea22fc912211a7c341b7444bb40a63aa88b14003f5fd1b105',
 'backtest_poisson_v2.py':'45c77e127cd91e3283ea16b159b453452aabcfa720077423514cf98a6f6d9962',
 'src/model.py':'632bf349b7999049ddb6cb2b7f86309c823ba465595ec43c483691cbd36cfe89',
 'src/fixture_identity.py':'b1cfcb5a3befd25102612674929765b4ae7566592926ac675161d500ba870fef',
 'src/team_aliases.py':'b53b288f0696c7cd79cca6a197e770fa7e7ce7bbc2bd862082490c4484db9883',
}

def trial_packed(obj):
    return json.dumps(obj,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':'))

def trial_timestamp(value):
    # Trial-generated metadata and staged source evidence must retain an offset.
    if not isinstance(value,str) or len(value)<16:raise ValueError('Missing/invalid trial UTC timestamp')
    dt=datetime.fromisoformat(value.replace('Z','+00:00'))
    if dt.tzinfo is None:raise ValueError('Naive trial timestamp')
    return dt.astimezone(timezone.utc)

def trial_fixture_timestamp(value,field):
    # The production schema stores UTC in kickoff_utc and uses SQLite
    # CURRENT_TIMESTAMP (UTC, without offset) for updated_at. The established
    # paper_predictions.utc() and lifecycle gates use this same UTC convention.
    # Normalize only these two trusted source columns, not arbitrary timestamps.
    if field not in ('kickoff_utc','updated_at'):raise ValueError('Unknown production timestamp field')
    try:
        if isinstance(value,str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?',value):
            return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        return trial_timestamp(value)
    except (ValueError,TypeError,OverflowError) as exc:
        raise ValueError('Invalid production '+field+' UTC timestamp') from exc

def trial_hashes():
    actual={name:digest((ROOT/name).read_bytes()) for name in TRIAL_FROZEN}
    for name,expected in TRIAL_FROZEN.items():
        if actual[name]!=expected:raise ValueError('Frozen trial dependency changed: '+name)
    actual['league_research.py']=digest(Path(__file__).read_bytes())
    return actual

def trial_probabilities(prediction):
    from math import isfinite
    base,challenger,league=prediction
    if base[0]!=challenger[0]:raise ValueError('Frozen Over 1.5 parity failure')
    out={}
    for name,p in zip(TRIAL_MODELS,(league,base,challenger)):
        if len(p)!=6 or any(type(x) not in (float,int) or not isfinite(x) or not 0<=x<=1 for x in p) or abs(sum(p[1:4])-1)>1e-9:
            raise ValueError('Invalid trial distribution')
        out[name]=dict(zip(TRIAL_MARKETS,p))
    return out

def trial_history(target,ss,now):
    """Same dated, division-isolated evidence gate as the alias review.
    Snapshot content is already verified by latest(). No future seasons/rows.
    """
    if len(ss)<2:return None,'season gap review'
    cutoff=now.date().isoformat(); ids=set(); dates=set(); periods=[]; rows=[]; evidence=[]; counts=Counter(); league_keys=set()
    for season,(snap,rr) in sorted(ss.items(),key=lambda item:season_key(item[0])):
        if not rr:return None,'empty season review'
        if snap[5]!=cutoff:return None,'history cutoff review'
        if trial_timestamp(snap[6])>now:return None,'history timestamp review'
        if snap[1:3]!=target or snap[4]!=season:return None,'history identity review'
        league_keys.add(snap[3])
        periods.append((min(r[1] for r in rr),max(r[1] for r in rr)))
        evidence.append({'snapshot_id':snap[0],'season':season,'cutoff':snap[5],'source_sha256':snap[9],'league_key':snap[3],
                         'row_count':len(rr),'captured_at':snap[6]})
        for mid,day,k,h,a,hg,ag in rr:
            if day>=cutoff:return None,'history cutoff review'
            if mid in ids or (day,h,a) in dates:return None,'history overlap review'
            ids.add(mid);dates.add((day,h,a));counts.update((h,a))
            rows.append((date.fromisoformat(day),' | '.join(target),h,a,hg,ag))
    if len(league_keys)!=1:return None,'history identity review'
    if any(a[1]>=b[0] for a,b in zip(periods,periods[1:])):return None,'history overlap review'
    rows.sort()
    return {'rows':rows,'counts':counts,'evidence':evidence,'history_sha256':digest(repr(rows).encode('utf-8'))},None

def trial_states(rows,model,dynamic):
    hist=model._HybridHistory();dyn=dynamic()
    for _,items in groupby(rows,key=lambda row:row[0]):
        batch=list(items)
        for _,_,h,a,hg,ag in batch:hist.add(h,a,hg,ag)
        dyn.update_day(batch)
    return hist,dyn

def trial_validate(row):
    if row.get('schema')!=1 or row.get('identity_status')!='provisional_unverified' or not row.get('event_id'):
        raise ValueError('Invalid trial record identity')
    if not all(isinstance(row.get(k),str) and row[k] for k in ('country','competition','home','away','canonical_home','canonical_away')):
        raise ValueError('Invalid trial team/competition')
    identity=(row['country'],row['competition'])
    expected=PROVIDER_IDS.get(identity)
    if not expected or row.get('category_id')!='sr:category:'+expected[0] or row.get('tournament_id')!='sr:tournament:'+expected[1]:
        raise ValueError('Invalid stored trial league identity')
    if row['home']==row['away'] or row['canonical_home']==row['canonical_away']:
        raise ValueError('Invalid trial team pair')
    raw=row.get('fixture_raw_json')
    if not isinstance(raw,str) or digest(raw.encode('utf-8'))!=row.get('fixture_sha256'):raise ValueError('Fixture evidence mismatch')
    json.loads(raw)
    prediction=trial_timestamp(row['predicted_at_utc'])
    kickoff=trial_timestamp(row['kickoff_utc']);updated=trial_timestamp(row['fixture_updated_at'])
    if not prediction<kickoff or updated>prediction or row.get('history_cutoff')!=prediction.date().isoformat():
        raise ValueError('Invalid trial prediction time')
    age=row.get('snapshot_max_age_minutes')
    if type(age) is not int or not 1<=age<=1440 or (prediction-updated).total_seconds()>age*60:
        raise ValueError('Invalid trial freshness metadata')
    if 'recorded_at_utc' in row:
        recorded=trial_timestamp(row['recorded_at_utc'])
        if not prediction<=recorded<kickoff or recorded.date()!=prediction.date() or (recorded-updated).total_seconds()>age*60:
            raise ValueError('Invalid trial recording time')
    ev=row.get('history_evidence')
    if not isinstance(ev,list) or len(ev)<2 or len({x['snapshot_id'] for x in ev})!=len(ev) or len({x['season'] for x in ev})!=len(ev):
        raise ValueError('Invalid history evidence')
    if any(x['cutoff']!=row['history_cutoff'] or x['row_count']<1 or trial_timestamp(x['captured_at'])>prediction or not re.fullmatch('[a-f0-9]{64}',x['source_sha256']) for x in ev):
        raise ValueError('Invalid trial history evidence')
    sources=row.get('sources')
    if not isinstance(sources,dict) or not re.fullmatch('[a-f0-9]{64}',row.get('history_sha256','')):raise ValueError('Invalid trial provenance')
    if any(sources.get(name)!=want for name,want in TRIAL_FROZEN.items()) or not re.fullmatch('[a-f0-9]{64}',sources.get('league_research.py','')):
        raise ValueError('Invalid frozen model provenance')
    probs=row['probabilities']
    if set(probs)!=set(TRIAL_MODELS) or any(set(probs[name])!=set(TRIAL_MARKETS) for name in TRIAL_MODELS):
        raise ValueError('Incomplete trial distributions')
    p,b,q=(tuple(probs[name][market] for market in TRIAL_MARKETS) for name in ('hybrid_v2','league','challenger_v3'))
    trial_probabilities((p,q,b))

def trial_existing(con):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TRIAL_TABLE,)).fetchone():return {}
    result={}
    for eid,payload,sha in con.execute('SELECT event_id,payload,payload_sha256 FROM bulk_trial_forecasts'):
        if digest(payload.encode('utf-8'))!=sha:raise ValueError('Trial record hash mismatch')
        row=json.loads(payload);trial_validate(row)
        if row['event_id']!=eid or eid in result or 'recorded_at_utc' not in row:
            raise ValueError('Trial record key/recording mismatch')
        result[eid]=row
    return result

def trial_prepare(data,production,identity,model,dynamic,predict,now,age,old,sources):
    from datetime import timedelta
    counts=Counter();out=[];by_league=Counter();seen=set();cache={}
    # All fixtures in this batch share one read-only database snapshot and
    # prediction-time evidence horizon, not their individual future match dates.
    query="""SELECT event_id,home_team,away_team,raw_json,kickoff_utc,updated_at FROM fixtures
        WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?) ORDER BY event_id"""
    for eid,h,a,raw,k,updated in production.execute(query,(now.isoformat(),now.isoformat(),f'-{age} minutes',now.isoformat())):
        country,cat,tour,tid=identity.fixture_identity(raw);target=(country,tour)
        if target not in data:continue
        expected=PROVIDER_IDS.get(target)
        if expected is None or (cat,tid)!=('sr:category:'+expected[0],'sr:tournament:'+expected[1]):
            counts['provider identity review']+=1;continue
        if not eid or eid in seen:raise ValueError('Missing/duplicate event ID')
        seen.add(eid);counts['fresh staged-league fixtures']+=1
        start,up=trial_fixture_timestamp(k,'kickoff_utc'),trial_fixture_timestamp(updated,'updated_at')
        if not start>now or not now-timedelta(minutes=age)<=up<=now:
            counts['fixture timestamp review']+=1;continue
        if eid in old:
            saved=old[eid]
            unchanged=all(saved[key]==value for key,value in [('country',country),('competition',tour),('category_id',cat),('tournament_id',tid),
                       ('home',h),('away',a),('kickoff_utc',start.isoformat())])
            counts['already recorded' if unchanged else 'recorded fixture identity changed review']+=1
            continue
        if target not in cache:
            evidence,reason=trial_history(target,data[target],now)
            states=trial_states(evidence['rows'],model,dynamic) if evidence is not None else None
            cache[target]=(evidence,reason,states)
        evidence,reason,states=cache[target]
        if reason:counts[reason]+=1;continue
        ch,ca=(proposed_name(target,name,evidence['counts']) for name in (h,a))
        if not ch or not ca or ch==ca:
            counts['unresolved identity review']+=1;continue
        if min(evidence['counts'][ch],evidence['counts'][ca])<model.MIN_HISTORY_MATCHES:
            counts['insufficient proposed history']+=1;continue
        prediction=predict(*states,ch,ca,model)
        if prediction is None:counts['model evidence gate']+=1;continue
        row={'schema':1,'event_id':eid,'identity_status':'provisional_unverified',
             'country':country,'competition':tour,'category_id':cat,'tournament_id':tid,
             'home':h,'away':a,'canonical_home':ch,'canonical_away':ca,
             'kickoff_utc':start.isoformat(),'predicted_at_utc':now.isoformat(),'fixture_updated_at':up.isoformat(),
             'fixture_raw_json':raw,'fixture_sha256':digest(raw.encode('utf-8')),
             'history_cutoff':now.date().isoformat(),'snapshot_max_age_minutes':age,
             'history_evidence':evidence['evidence'],'history_sha256':evidence['history_sha256'],
             'sources':sources,'probabilities':trial_probabilities(prediction)}
        trial_validate(row)
        out.append(row);counts['new provisional trial fixtures']+=1;by_league[target]+=1
    return out,counts,by_league

def trial_recheck_production(production,out,now):
    # A second, current read-only snapshot just before committing; reject the
    # entire batch if any source fixture was changed/rejected/purged.
    for row in out:
        actual=production.execute('SELECT home_team,away_team,raw_json,kickoff_utc,updated_at,status FROM fixtures WHERE event_id=?',(row['event_id'],)).fetchall()
        if len(actual)!=1:raise ValueError('Trial fixture disappeared or duplicated; refresh and retry')
        h,a,raw,k,up,status=actual[0]
        if status!='not start' or (h,a,raw)!=(row['home'],row['away'],row['fixture_raw_json']) or trial_fixture_timestamp(k,'kickoff_utc').isoformat()!=row['kickoff_utc'] or trial_fixture_timestamp(up,'updated_at').isoformat()!=row['fixture_updated_at']:
            raise ValueError('Trial fixture changed after preparation; refresh and retry')
        if not now<trial_fixture_timestamp(k,'kickoff_utc') or trial_fixture_timestamp(up,'updated_at')>now:
            raise ValueError('Trial fixture time changed; refresh and retry')

def trial_insert(con,out,now):
    """Caller holds BEGIN IMMEDIATE on the existing research DB.
    No replace/ignore: duplicates fail and caller rolls back the entire batch.
    """
    if not out:return 0
    con.execute(TRIAL_SCHEMA)
    for row in out:
        row={**row,'recorded_at_utc':now.isoformat()}
        trial_validate(row)
        payload=trial_packed(row)
        con.execute('INSERT INTO bulk_trial_forecasts(event_id,payload,payload_sha256) VALUES(?,?,?)',
                    (row['event_id'],payload,digest(payload.encode('utf-8'))))
    return len(out)

def trial_report(con,now):
    if con.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Research DB integrity failure')
    existing=trial_existing(con);statuses=Counter();leagues=defaultdict(Counter)
    for row in existing.values():
        status='scheduled at recorded kickoff' if trial_timestamp(row['kickoff_utc'])>now else 'past recorded kickoff; result unverified'
        if trial_timestamp(row['recorded_at_utc'])>now:raise ValueError('Stored recording time is in the future')
        statuses[status]+=1;leagues[(row['country'],row['competition'])][status]+=1
    print('BULK PROVISIONAL PAPER TRIAL | UTC:',now.isoformat(),'|',CREDIT)
    for target,counts in sorted(leagues.items()):print(*target,'| fixtures:',sum(counts.values()),'|',dict(counts))
    print('Recorded trial fixtures:',len(existing),'| model forecasts:',len(existing)*3,'| market observations:',len(existing)*18)
    print('Recorded kickoff status:',dict(statuses))
    print('Evidence-backed graded fixtures: 0 | performance N/A (grading not implemented in this trial).')
    print('Provisional identities; no independent identity approval, no profitability inference. READ ONLY.')
    return existing

def run_trial(record=False):
    sources=trial_hashes()
    import research_challenger_check as check
    import research_models_v3 as research
    from src import model,fixture_identity as identity
    if model.MODEL_VERSION!='hybrid_v2':raise ValueError('Unexpected production model')
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=age<=1440:raise ValueError('Invalid snapshot age')
    path=ROOT/'data'/'real_football.db'
    if DB.is_symlink() or DB.resolve()==path.resolve() or (DB.exists() and path.exists() and os.path.samefile(DB,path)):
        raise ValueError('Unsafe trial database path')
    if record:
        con=sqlite3.connect(DB.resolve().as_uri()+'?mode=rw',uri=True,timeout=20)
    else:con=db_open(DB)
    with closing(con):
        con.execute('BEGIN IMMEDIATE' if record else 'BEGIN')
        if con.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Research DB integrity failure')
        data=latest(con);old=trial_existing(con);now=utcnow()
        with closing(db_open(path)) as prod:
            prod.execute('BEGIN')
            out,counts,leagues=trial_prepare(data,prod,identity,model,research.Dynamic,check.predict,now,age,old,sources)
        print('BULK PROVISIONAL PAPER TRIAL | snapshot UTC:',now.isoformat(),'| cutoff (exclusive):',now.date())
        for target,n in sorted(leagues.items()):print(*target,'| new provisional fixtures:',n)
        print('Counts:',dict(counts))
        print('New trial fixtures:',len(out),'| model forecasts:',len(out)*3,'| market observations:',len(out)*18)
        print('Existing trial fixtures:',len(old))
        if not record:
            print('PREVIEW ONLY. No writes. All identities remain provisional; no production changes.')
            return
        if not out:
            con.rollback();print('Nothing new to record. No writes.');return
        if trial_hashes()!=sources:raise ValueError('Trial sources changed during preparation')
        with closing(db_open(path)) as prod:
            prod.execute('BEGIN')
            recorded=utcnow();trial_recheck_production(prod,out,recorded)
            n=trial_insert(con,out,recorded)
            # Recheck wall-clock freshness and kickoff immediately before commit.
            final=utcnow()
            for row in out:trial_validate({**row,'recorded_at_utc':final.isoformat()})
            con.commit()
        print('RECORDED provisional trial fixtures:',n,'| total:',len(old)+n)
        print('Only the isolated research DB was changed. No grades, production writes, provider requests or bookings.')

def trial_tests():
    from datetime import timedelta
    from types import SimpleNamespace
    from contextlib import redirect_stdout
    import io
    target=('Germany','3. Liga');now=datetime(2026,12,15,12,tzinfo=timezone.utc)
    sources={**TRIAL_FROZEN,'league_research.py':'a'*64}
    assert trial_fixture_timestamp('2026-12-15 12:00:00','updated_at')==now
    assert trial_fixture_timestamp('2026-12-15T12:00:00','kickoff_utc')==now
    assert trial_fixture_timestamp('2026-12-15T13:00:00+01:00','kickoff_utc')==now
    for invalid in ('2026-12-15','2026-12-15T12:00','bad',None):
        try:trial_fixture_timestamp(invalid,'updated_at')
        except ValueError:pass
        else:raise AssertionError('Invalid fixture timestamp accepted')
    try:trial_timestamp('2026-12-15 12:00:00')
    except ValueError:pass
    else:raise AssertionError('Naive trial provenance accepted')
    def snap(sid,season,rows):
        return ((sid,*target,'germany3',season,now.date().isoformat(),(now-timedelta(minutes=1)).isoformat(),1,'url','b'*64,b'',len(rows),'{}'),rows)
    data={target:{'2025-2026':snap(1,'2025-2026',[(str(i),f'2026-05-{i+1:02}',None,'Duisburg','RW Essen',2,1) for i in range(5)]),
                  '2026-2027':snap(2,'2026-2027',[('new','2026-08-01',None,'Duisburg','RW Essen',1,1)])}}
    class History:
        def __init__(self):self.rows=[]
        def add(self,*r):self.rows.append(r)
    class Dynamic:
        def __init__(self):self.rows=[]
        def update_day(self,r):self.rows.extend(r)
    model=SimpleNamespace(_HybridHistory=History,MIN_HISTORY_MATCHES=5)
    def predict(h,d,home,away,m):
        assert len(h.rows)==len(d.rows)==6 and (home,away)==('Duisburg','RW Essen')
        assert all(row[0]<now.date() for row in d.rows)
        return ((.7,.5,.3,.2,.8,.5),(.7,.4,.3,.3,.7,.6),(.6,.4,.3,.3,.7,.6))
    assert trial_history(target,data[target],now)[1] is None
    assert trial_history(target,{'2025-2026':data[target]['2025-2026']},now)[1]=='season gap review'
    assert trial_history(target,data[target],now+timedelta(days=1))[1]=='history cutoff review'
    bad={**data[target],'2026-2027':snap(2,'2026-2027',[('new','2026-12-15',None,'Duisburg','RW Essen',1,1)])}
    assert trial_history(target,bad,now)[1]=='history cutoff review'
    bad={**data[target],'2026-2027':snap(2,'2026-2027',[('0','2026-08-01',None,'Duisburg','RW Essen',1,1)])}
    assert trial_history(target,bad,now)[1]=='history overlap review'
    identity=SimpleNamespace(fixture_identity=lambda raw:tuple(json.loads(raw)))
    raw=trial_packed(['Germany','sr:category:30','3. Liga','sr:tournament:491'])
    wrong=trial_packed(['Germany','sr:category:30','3. Liga','sr:tournament:999'])
    with tempfile.TemporaryDirectory() as tmp:
        prod=Path(tmp)/'production.db';research_db=Path(tmp)/'research.db'
        with closing(sqlite3.connect(prod)) as c:
            c.execute('CREATE TABLE fixtures(event_id PRIMARY KEY,home_team,away_team,raw_json,kickoff_utc,updated_at,status)')
            for eid,h,r,k,up in [('good','MSV Duisburg',raw,now+timedelta(hours=2),now),
                                   ('held','Fortuna D',raw,now+timedelta(hours=2),now),
                                   ('wrong','MSV Duisburg',wrong,now+timedelta(hours=2),now),
                                   ('stale','MSV Duisburg',raw,now+timedelta(hours=2),now-timedelta(minutes=31)),
                                   ('future_update','MSV Duisburg',raw,now+timedelta(hours=2),now+timedelta(minutes=1)),
                                   ('past','MSV Duisburg',raw,now-timedelta(minutes=1),now)]:
                # Mirror production storage, including SQLite CURRENT_TIMESTAMP.
                c.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?)',(eid,h,'Rot-Weiss Essen',r,k.isoformat(),up.strftime('%Y-%m-%d %H:%M:%S'),'not start'))
            c.commit()
        prior=digest(prod.read_bytes())
        with closing(db_open(research_db,True)) as c:
            c.execute('CREATE TABLE protected_history(x)');c.execute('INSERT INTO protected_history VALUES(42)');c.commit()
        research_before=digest(research_db.read_bytes())
        with closing(db_open(prod)) as p,closing(db_open(research_db)) as c:
            out,counts,leagues=trial_prepare(data,p,identity,model,Dynamic,predict,now,30,trial_existing(c),sources)
            assert len(out)==1 and counts=={'fresh staged-league fixtures':2,'new provisional trial fixtures':1,'unresolved identity review':1,'provider identity review':1}
            assert leagues=={target:1}
            trial_recheck_production(p,out,now)
            row=out[0];assert len(row['probabilities'])==3 and all(len(x)==6 for x in row['probabilities'].values())
        assert digest(research_db.read_bytes())==research_before
        with closing(sqlite3.connect(research_db)) as c:
            with c:assert trial_insert(c,out,now)==1
            old=trial_existing(c)
            assert old['good']['identity_status']=='provisional_unverified'
            assert c.execute('SELECT x FROM protected_history').fetchall()==[(42,)]
            try:
                with c:trial_insert(c,[{**out[0],'event_id':'new'},out[0]],now)
            except sqlite3.IntegrityError:pass
            else:raise AssertionError('Duplicate trial record was accepted')
            assert set(trial_existing(c))=={'good'}
            try:
                with c:trial_insert(c,[{**out[0],'event_id':'expired'}],now+timedelta(hours=3))
            except ValueError:pass
            else:raise AssertionError('Expired trial record accepted')
            with redirect_stdout(io.StringIO()):
                assert set(trial_report(c,now))=={'good'}
            with closing(db_open(prod)) as p:
                again,counts,_=trial_prepare(data,p,identity,model,Dynamic,predict,now,30,old,sources)
                assert not again and counts['already recorded']==1
        assert digest(prod.read_bytes())==prior
        with closing(sqlite3.connect(research_db)) as c:
            with c:c.execute("UPDATE bulk_trial_forecasts SET payload='{}'")
            try:trial_existing(c)
            except ValueError:pass
            else:raise AssertionError('Tampered trial payload accepted')
    print('Bulk trial tests passed: isolated prior-day evidence, scope, held aliases, stale/past exclusion, distributions, repeat prevention, transactional rollback, read-only preview and production, record integrity, legacy SQLite UTC timestamps.')

def trial_result_candidates(existing,data,now):
    """Find archive-backed candidates, not grades. No fuzzy/date-shift matches."""
    status_counts=Counter();candidates=[]
    for eid,row in sorted(existing.items()):
        kickoff=trial_timestamp(row['kickoff_utc'])
        if kickoff>=now:
            status_counts['scheduled future']+=1;continue
        day=kickoff.date().isoformat()
        if day>=now.date().isoformat():
            status_counts['same UTC day; await results']+=1;continue
        target=(row['country'],row['competition'])
        bindings={(x['season'],x['league_key']) for x in row['history_evidence']}
        matching_archive=False;matches=[]
        for season,(snap,rr) in data.get(target,{}).items():
            if (season,snap[3]) not in bindings or snap[5]<=day:continue
            captured=trial_timestamp(snap[6])
            if captured<=kickoff or captured>now or snap[5]>now.date().isoformat():continue
            matching_archive=True
            for mid,ds,start,h,a,hg,ag in rr:
                if (ds,h,a)!=(day,row['canonical_home'],row['canonical_away']):continue
                matches.append((snap,mid,ds,start,h,a,hg,ag))
        if not matching_archive:
            status_counts['awaiting newer result archive']+=1;continue
        if not matches:
            status_counts['no exact dated result; review rescheduling/identity']+=1;continue
        if len(matches)!=1:
            status_counts['ambiguous dated result; withheld']+=1;continue
        snap,mid,ds,start,h,a,hg,ag=matches[0]
        if start and trial_timestamp(start)!=kickoff:
            status_counts['source kickoff mismatch; withheld']+=1;continue
        # latest() already validated normalized rows against the raw archive.
        # Preserve the exact source row + explicit status for future human review.
        raw_matches=[m for m in json.loads(snap[10])['matches'] if str(m.get('id'))==mid]
        if len(raw_matches)!=1:
            status_counts['ambiguous raw source event; withheld']+=1;continue
        source_row=raw_matches[0]
        proof={'event_id':eid,'forecast_sha256':digest(trial_packed(row).encode('utf-8')),
               'country':target[0],'competition':target[1],'source_snapshot_id':snap[0],
               'source_archive_sha256':snap[9],'source_league_key':snap[3],'source_season':snap[4],
               'source_match_id':mid,'source_match_sha256':digest(trial_packed(source_row).encode('utf-8')),
               'source_cutoff':snap[5],'source_captured_at_utc':snap[6],'date':ds,
               'recorded_kickoff_utc':row['kickoff_utc'],'source_kickoff_utc':start,
               'canonical_home':h,'canonical_away':a,'home_goals':hg,'away_goals':ag,
               'source_status':source_row.get('status'),'identity_status':'provisional_unverified'}
        proof['review_sha256']=digest(trial_packed(proof).encode('utf-8'))
        candidates.append(proof)
        label='exact kickoff review candidate' if start else 'date-only review candidate'
        status_counts[label]+=1
    # A source event must not be assigned to multiple provider events. Treat
    # alternate provider IDs as an ambiguity, not as separate scored matches.
    duplicates=Counter((p['source_league_key'],p['source_match_id']) for p in candidates)
    clean=[]
    for p in candidates:
        if duplicates[(p['source_league_key'],p['source_match_id'])]>1:
            label='exact kickoff review candidate' if p['source_kickoff_utc'] else 'date-only review candidate'
            status_counts[label]-=1;status_counts['source event assigned more than once; withheld']+=1
        else:clean.append(p)
    return +status_counts,clean

def trial_results_audit(con,now):
    con.execute('BEGIN')
    if con.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Research database integrity failure')
    existing=trial_existing(con)
    data=latest(con) if any(trial_timestamp(r['kickoff_utc']).date()<now.date() for r in existing.values()) else {}
    statuses,candidates=trial_result_candidates(existing,data,now)
    print('BULK RESULT CANDIDATE AUDIT | UTC:',now.isoformat(),'|',CREDIT)
    for proof in candidates:
        print('REVIEW',proof['event_id'],proof['country'],proof['competition'],proof['canonical_home'],'vs',proof['canonical_away'],
              '| score:',str(proof['home_goals'])+':'+str(proof['away_goals']),'| source match:',proof['source_match_id'],
              '| source status:',proof['source_status'],'| kickoff:',proof['source_kickoff_utc'] or 'DATE ONLY',
              '| snapshot:',proof['source_snapshot_id'],'| review SHA256:',proof['review_sha256'])
    print('Result audit:',dict(statuses))
    print('Recorded fixtures:',len(existing),'| archive-backed review candidates:',len(candidates),'| actual grades written: 0')
    print('READ ONLY. Candidate scores are not independently verified final outcomes. Identity/phase/score review required before grading.')
    return statuses,candidates

def trial_refresh_targets(existing,now):
    """Only refresh the most recent originally bound season for past-day fixtures."""
    targets=defaultdict(set)
    for row in existing.values():
        kickoff=trial_timestamp(row['kickoff_utc'])
        if kickoff.date()>=now.date():continue
        evidence=max(row['history_evidence'],key=lambda e:season_key(e['season']))
        start,end=season_key(evidence['season'])
        if not start<=kickoff.year<=end:continue
        target=(row['country'],row['competition'])
        targets[target].add((evidence['league_key'],evidence['season']))
    return targets

def run_trial_result_refresh():
    # This network operation is explicit and uses only the original authorized
    # source, the existing rate limiter, and the separate research database.
    # No production fixture collection, forecast rewrites, or grading.
    with closing(db_open(DB)) as con:
        con.execute('BEGIN')
        if con.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Research database integrity failure')
        existing=trial_existing(con)
        now=utcnow();cutoff=now.date();pending=trial_refresh_targets(existing,now)
    if not pending:
        print('No earlier UTC-day trial fixtures eligible for result refresh. Zero network requests or writes.');return 0
    if DB.is_symlink() or (ROOT/'data'/'real_football.db').resolve()==DB.resolve() or ((ROOT/'data'/'real_football.db').exists() and os.path.samefile(ROOT/'data'/'real_football.db',DB)):
        raise ValueError('Unsafe trial result database path')
    target_defs={t[:2]:t for t in TARGETS}
    client=Client(os.environ.get('FOOTBALL_CHARTS_API_KEY','').strip())
    raw=client.get('/leagues/');entries=catalog_entries(raw)
    # Refuse inconsistent original source bindings and catalogue ambiguity.
    failures=0
    with closing(db_open(DB,True)) as con:
        cid=save_catalog(con,raw,utcnow())
        for target,bindings in sorted(pending.items()):
            entry,reason=match_catalog(target_defs[target],entries)
            if not entry or len(bindings)!=1:
                print('WITHHELD',*target,'|',reason or 'conflicting trial source binding');failures+=1;continue
            key,season=next(iter(bindings))
            if entry['league']!=key or season not in entry['seasons']:
                print('WITHHELD',*target,'| original result source/season not confirmed');failures+=1;continue
            if utcnow().date()!=cutoff:
                print('STOP REQUESTS: UTC day changed; run again');return 2
            previous=con.execute('SELECT * FROM snapshots WHERE country=? AND competition=? AND league_key=? AND season=? AND cutoff=? ORDER BY id DESC LIMIT 1',(*target,key,season,cutoff.isoformat())).fetchone()
            if previous:
                verify_snapshot(con,previous)
                print('CACHED',*target,season,'| same UTC-day archive');continue
            try:
                blob=client.get(f'/leagues/{key}/results/?'+urlencode({'season':season}))
                if utcnow().date()!=cutoff:
                    print('STOP REQUESTS: UTC day changed; run again');return 2
                count,skips=save_results(con,target_defs[target],entry,season,cutoff,cid,blob,utcnow())
                print('STAGED RESULTS',*target,season,'|',count,'rows | excluded',skips)
            except Limit as exc:
                print('STOP REQUESTS:',exc);return 2
            except (ValueError,RuntimeError,URLError,sqlite3.Error) as exc:
                print('FAILED',*target,'|',str(exc));failures+=1
    print('Result archive requests:',client.calls,'| failures:',failures)
    print('Only research archive evidence updated. No forecast or grade changes. Run --trial-results-audit next.')
    return 2 if failures else 0

def trial_result_tests():
    from datetime import timedelta
    from contextlib import redirect_stdout
    import io
    kickoff=datetime(2026,12,15,14,tzinfo=timezone.utc)
    now=kickoff+timedelta(days=1)
    target=('Germany','3. Liga')
    row={'event_id':'test','country':target[0],'competition':target[1],'canonical_home':'Duisburg','canonical_away':'RW Essen',
         'kickoff_utc':kickoff.isoformat(),'history_evidence':[{'season':'2026-2027','league_key':'germany3'}]}
    existing={'test':row}
    assert trial_refresh_targets(existing,kickoff)=={}
    assert trial_refresh_targets(existing,now)=={target:{('germany3','2026-2027')}}
    assert trial_result_candidates(existing,{},kickoff-timedelta(minutes=1))[0]=={'scheduled future':1}
    assert trial_result_candidates(existing,{},kickoff+timedelta(hours=3))[0]=={'same UTC day; await results':1}
    assert trial_result_candidates(existing,{},now)[0]=={'awaiting newer result archive':1}
    entry={'league':'germany3','name':'3. Liga','country':'Germany','type':'league','seasons':['2026-2027']}
    cat=json.dumps({'leagues':[entry],'count':1}).encode()
    match={'id':21,'date':'2026-12-15','kickoff_utc':kickoff.isoformat(),'homeTeam':'Duisburg','awayTeam':'RW Essen','score':'2:1','stage':'league','status':'FT'}
    def stage(con,m,stamp):
        cid=save_catalog(con,cat,stamp)
        blob=json.dumps({'league':'germany3','season':'2026-2027','matches':[m],'count':1}).encode()
        save_results(con,TARGETS[1],entry,'2026-2027',stamp.date(),cid,blob,stamp)
        return latest(con)
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'research.db'
        with closing(db_open(path,True)) as con:
            assert trial_result_candidates(existing,stage(con,match,now),now)[0]=={'exact kickoff review candidate':1}
            stats,proof=trial_result_candidates(existing,latest(con),now)
            assert len(proof)==1 and proof[0]['home_goals']==2 and proof[0]['source_status']=='FT'
            assert len(proof[0]['review_sha256'])==64
            assert trial_result_candidates({'test':row,'dup':{**row,'event_id':'dup'}},latest(con),now)[0]=={'source event assigned more than once; withheld':2}
            later=now+timedelta(days=1)
            assert trial_result_candidates(existing,stage(con,{**match,'kickoff_utc':None},later),later)[0]=={'date-only review candidate':1}
            later+=timedelta(days=1)
            assert trial_result_candidates(existing,stage(con,{**match,'kickoff_utc':(kickoff+timedelta(minutes=5)).isoformat()},later),later)[0]=={'source kickoff mismatch; withheld':1}
            later+=timedelta(days=1)
            assert trial_result_candidates(existing,stage(con,{**match,'homeTeam':'Other'},later),later)[0]=={'no exact dated result; review rescheduling/identity':1}
        before=digest(path.read_bytes())
        with closing(db_open(path)) as con,redirect_stdout(io.StringIO()):
            assert trial_results_audit(con,later)==(Counter(),[])
        assert digest(path.read_bytes())==before
    print('Result audit tests passed: future/same-day exclusion, original source scope, exact kickoff and date-only evidence, kickoff mismatch, no false identity match, duplicate source withholding, read-only audit.')

# Fixed retrospective shortlist from the December 15 review. No automatic
# model promotion: passing markets can be displayed privately as provisional.
# Draw-only and double-chance betting eligibility were not validated here.
EXPANSION_SHORTLIST={
 ('Netherlands','Eerste Divisie'):('over15','1x2'),
 ('Romania','Superliga'):('over15','1x2'),
 ('England Amateur','National League South'):('over15','1x2'),
 ('Poland','Ekstraklasa'):('over15','1x2'),
 ('USA','MLS'):('over15','1x2'),
 ('Portugal','Liga Portugal 2'):('over15',),
 ('Germany','3. Liga'):('1x2',),
 ('Saudi Arabia','Saudi Pro League'):('1x2',),
 ('Turkiye','1. Lig'):('1x2',),
 ('Netherlands','Tweede Divisie'):('1x2',),
}
EXPANSION_MIN_SAMPLE=100
EXPANSION_MIN_COVERAGE=.80
EXPANSION_MARKETS={'over15':('over15',),'1x2':('home_win','draw','away_win')}

def expansion_screen(summary):
    """Descriptive historical screen, not independent or live validation."""
    from math import isfinite
    passed={}; reasons={}
    for target,markets in EXPANSION_SHORTLIST.items():
        result=summary.get(target)
        if not result:
            reasons[target]='no usable transfer backtest';continue
        models=result['models'];base=models['league'];candidate=models['hybrid_v2']
        n,total=candidate['n'],candidate['target']
        if (base['n'],base['target'])!=(n,total):raise ValueError('Expansion sample mismatch')
        if type(n) is not int or type(total) is not int or not 0<=n<=total:
            raise ValueError('Invalid expansion evaluation counts')
        if n<EXPANSION_MIN_SAMPLE or not total or n/total<EXPANSION_MIN_COVERAGE:
            reasons[target]='sample/coverage not met';continue
        keep=[]
        for market in markets:
            cols=(market+'_brier',market+'_logloss')
            vals=[m[c] for m in (base,candidate) for c in cols]
            if any(not isfinite(v) or v<0 for v in vals):raise ValueError('Invalid expansion evaluation metric')
            if all(candidate[c]<base[c] for c in cols):keep.append(market)
        if keep:passed[target]=tuple(keep)
        else:reasons[target]='does not beat league benchmark on both metrics'
    return passed,reasons

def expansion_report(summary,passed,reasons):
    print('LEAGUE VALIDATION | descriptive transfer backtest | fixed shortlist |',CREDIT)
    print('Thresholds: >=100 historical fixtures, >=80% shared coverage, Hybrid V2 must beat league on Brier AND log loss.')
    print('Historical criteria were chosen after earlier development research, not an independent holdout.')
    for target,listed in EXPANSION_SHORTLIST.items():
        row=summary.get(target)
        if row:
            b,q=(row['models'][n] for n in ('league','hybrid_v2'))
            print(*target,'| scored:',f"{q['n']}/{q['target']}",'| allowed in provisional view:',','.join(passed.get(target,())) or 'none')
            for market in listed:
                print(' ',market,'| Hybrid / league Brier:',f"{q[market+'_brier']:.6f}/{b[market+'_brier']:.6f}",
                      '| log loss:',f"{q[market+'_logloss']:.6f}/{b[market+'_logloss']:.6f}",
                      '|', 'PASS' if market in passed.get(target,()) else 'HOLD')
        else:print(*target,'| unavailable')
        if target in reasons:print('  HOLD:',reasons[target])
    print('Historical-screened shortlist:',len(passed),'/',len(EXPANSION_SHORTLIST),'| provisional market groups:',sum(map(len,passed.values())))
    print('No identity approval, no live performance proof, no production activation or bookmaker edge claim.')

def expansion_rows(provisional,original,screen,con,market_probability):
    """Build a separate private preview, never a booking/selector structure."""
    existing={r['event_id']:r for r in original}
    if len(existing)!=len(original):raise ValueError('Duplicate original event ID')
    rows=[];seen=set()
    for row in provisional:
        eid=row['event_id']
        if eid in seen:raise ValueError('Duplicate provisional expansion fixture')
        seen.add(eid)
        if eid not in existing:raise ValueError('Expansion fixture absent from original production snapshot')
        if existing[eid].get('status')=='modelled' or existing[eid].get('probabilities'):
            raise ValueError('Original production overlap; expansion withheld')
        target=(row['country'],row['competition'])
        groups=screen.get(target,())
        if not groups:continue
        if row.get('identity_status')!='provisional_unverified':raise ValueError('Unexpected expansion identity status')
        hybrid=row['probabilities']['hybrid_v2']
        visible={}
        for market in groups:
            keys=EXPANSION_MARKETS[market]
            values={key:hybrid[key] for key in keys}
            # This verifies the existing market layout only; it is not a bet
            # recommendation, price/value threshold, or selection approval.
            prices=market_probability(con,eid,market)
            visible[market]={'forecast':values,'complete_market':bool(prices)}
        rows.append({'event_id':eid,'league':target,'fixture':row['home']+' vs '+row['away'],
                     'kickoff_utc':row['kickoff_utc'],'identity_status':row['identity_status'],
                     'market_groups':visible})
    return sorted(rows,key=lambda r:(r['kickoff_utc'],r['league'],r['event_id']))

def run_expansion(preview=False):
    # Keep the frozen production module, maps and all prospective dependencies
    # byte-for-byte unchanged. This command is local and read-only.
    sources=trial_hashes()
    from src import model,fixture_identity as identity
    import research_challenger_check as check
    import research_models_v3 as research
    if not DB.exists():raise ValueError('No research archive; stage data first')
    if model.MODEL_VERSION!='hybrid_v2':raise ValueError('Unexpected production model')
    with closing(db_open(DB)) as con:
        con.execute('BEGIN')
        if con.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Research DB integrity failure')
        data=latest(con)
        summary=backtest(con,data=data,selected=EXPANSION_SHORTLIST,verbose=False)
        passed,reasons=expansion_screen(summary)
        expansion_report(summary,passed,reasons)
        if not preview:return
        age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
        if not 1<=age<=1440:raise ValueError('Invalid snapshot age')
        now=utcnow()
        path=ROOT/'data'/'real_football.db'
        with closing(db_open(path)) as prod:
            prod.execute('BEGIN')
            original=model._analyse_at(prod,now,age)
            provisional,counts,_=trial_prepare({t:data[t] for t in passed if t in data},prod,identity,model,research.Dynamic,check.predict,now,age,{},sources)
            rows=expansion_rows(provisional,original,passed,prod,model._market_probability)
            stats=Counter()
            print('\nPRIVATE EXPANDED ANALYSIS | UTC:',now.isoformat(),'|',CREDIT)
            print('Identity status: provisional; these markets are NOT supplied to any booking, Telegram or production selector.')
            for row in rows:
                segments=[]
                for market,entry in row['market_groups'].items():
                    stats[market]+=1
                    if entry['complete_market']:stats[market+' complete']+=1
                    probability=' '.join(f'{k}={v:.1%}' for k,v in entry['forecast'].items())
                    segments.append(f'{market}: {probability} ['+('complete market' if entry['complete_market'] else 'no complete market')+']')
                print(row['kickoff_utc'],'|',*row['league'],'|',row['fixture'],'|',' | '.join(segments))
            if trial_hashes()!=sources:raise ValueError('Expansion sources changed during preview')
            baseline=sum(x.get('status')=='modelled' for x in original)
            print('Original production modelled:',baseline,'| original production unchanged')
            print('Additional provisional fixtures:',len(rows),'| group counts:',dict(stats))
            print('Expansion fixture gates:',dict(counts))
            print('Combined analytical coverage (not booking eligible):',baseline+len(rows))
            print('READ ONLY. No DB changes, bookings, network calls, selections or forecast records. Private research view only.')

def expansion_tests():
    import math
    target=('Netherlands','Eerste Divisie')
    base={'n':100,'target':125,'over15_brier':.20,'over15_logloss':.6,'1x2_brier':.70,'1x2_logloss':1.2}
    hybrid={**base,'over15_brier':.19,'over15_logloss':.59,'1x2_brier':.68,'1x2_logloss':1.19}
    def summary(b=base,h=hybrid):return {target:{'models':{'league':b,'hybrid_v2':h}}}
    assert expansion_screen(summary())[0]=={target:('over15','1x2')}
    assert expansion_screen(summary(h={**hybrid,'over15_brier':.2}))[0]=={target:('1x2',)}
    b={**base,'n':99};h={**hybrid,'n':99};assert not expansion_screen(summary(b,h))[0]
    b={**base,'target':126};h={**hybrid,'target':126};assert not expansion_screen(summary(b,h))[0]
    for bad in ({**hybrid,'n':101},{**hybrid,'over15_brier':math.nan}):
        try:expansion_screen(summary(h=bad))
        except ValueError:pass
        else:raise AssertionError('Invalid metric/sample accepted')
    q={'over15':.75,'home_win':.4,'draw':.3,'away_win':.3,'double_1x':.7,'double_x2':.6}
    fixture={'event_id':'new','country':target[0],'competition':target[1],
             'identity_status':'provisional_unverified','home':'A','away':'B','kickoff_utc':'2026-12-16T12:00:00+00:00',
             'probabilities':{'hybrid_v2':q}}
    original=[{'event_id':'new','status':'no history','probabilities':None},{'event_id':'old','status':'modelled','probabilities':{'over15':.55}}]
    before=trial_packed(original)
    def market_probability(con,eid,market):
        assert eid=='new' and market=='1x2';return {'Home':.4,'Draw':.3,'Away':.3}
    out=expansion_rows([fixture],original,{target:('1x2',)},None,market_probability)
    assert len(out)==1 and set(out[0]['market_groups'])=={'1x2'} and out[0]['market_groups']['1x2']['complete_market']
    assert trial_packed(original)==before and 'probabilities' not in out[0]
    assert expansion_rows([fixture],original,{},None,market_probability)==[]
    try:expansion_rows([{**fixture,'event_id':'old'}],original,{target:('1x2',)},None,market_probability)
    except ValueError:pass
    else:raise AssertionError('Production overlap accepted')
    print('Expansion tests passed: descriptive screen, shared sample floor and coverage, both metrics, market restrictions, no original forecast changes, no production overlap, separate non-booking output.')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--download',action='store_true');mode.add_argument('--report',action='store_true');mode.add_argument('--backtest',action='store_true');mode.add_argument('--self-test',action='store_true')
    mode.add_argument('--identity-review',action='store_true',help='Read-only comparison of provider identities and staged team names')
    mode.add_argument('--alias-review',action='store_true',help='Read-only proposed alias and history gate review')
    mode.add_argument('--trial-preview',action='store_true',help='Read-only bulk provisional paper forecast preview')
    mode.add_argument('--trial-record',action='store_true',help='Record first provisional forecasts only in the existing research DB')
    mode.add_argument('--trial-report',action='store_true',help='Read-only trial cohort and kickoff status report')
    mode.add_argument('--trial-results-audit',action='store_true',help='Read-only candidate matching against verified stored result archives')
    mode.add_argument('--trial-refresh-results',action='store_true',help='Explicitly refresh result archives only for prior UTC-day trial fixtures')
    mode.add_argument('--validate-leagues',action='store_true',help='Read-only fixed retrospective league/market screen')
    mode.add_argument('--analyse-expanded',action='store_true',help='Read-only private original plus provisional expansion analysis')
    p.add_argument('--accept-provisional-identities',action='store_true',help='Acknowledge research-only unverified identities when recording')
    p.add_argument('--seasons',type=int,choices=(2,3),default=2,help='3 only if source access permits; default current and previous')
    p.add_argument('--cutoff',type=date.fromisoformat,help='Exclusive UTC history date; reuse original cutoff when resuming another day')
    args=p.parse_args()
    if args.trial_record!=args.accept_provisional_identities:
        p.error('--trial-record requires --accept-provisional-identities (research-only; not identity approval)')
    self_test();identity_tests();proposal_tests();trial_tests();trial_result_tests();expansion_tests()
    if args.self_test:return 0
    if args.download:
        cutoff=args.cutoff or utcnow().date()
        if cutoff>utcnow().date():raise ValueError('Cutoff must not be in the future')
        print('Exclusive UTC history cutoff:',cutoff)
        with closing(db_open(DB,True)) as con:
            try:partial=download(con,cutoff,args.seasons,os.environ.get('FOOTBALL_CHARTS_API_KEY','').strip())
            except Limit as exc:print('STOP REQUESTS:',exc);partial=True
            report(con)
        print('Saved:',DB)
        return 2 if partial else 0
    if not DB.exists():raise ValueError('Run --download first')
    if args.validate_leagues or args.analyse_expanded:
        run_expansion(args.analyse_expanded);return 0
    if args.trial_refresh_results:return run_trial_result_refresh()
    if args.trial_preview or args.trial_record:
        run_trial(args.trial_record);return 0
    with closing(db_open(DB)) as con:
        if args.backtest:backtest(con)
        elif args.trial_report:trial_report(con,utcnow())
        elif args.trial_results_audit:trial_results_audit(con,utcnow())
        elif args.identity_review or args.alias_review:run_identity_review(con,args.alias_review)
        else:report(con)
    return 0

if __name__=='__main__':
    try:sys.exit(main())
    except (ValueError,RuntimeError,sqlite3.Error,URLError) as exc:raise SystemExit('STOPPED: '+str(exc))
