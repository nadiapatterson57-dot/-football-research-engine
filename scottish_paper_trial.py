"""Record a separate, fixed-stage Scottish paper trial. No production writes or provider requests.
This first-stage recorder is valid only on the UTC day of the verified archive cutoff.
No result grading or production integration is performed here.
"""
import sys
sys.dont_write_bytecode = True
import argparse, json, os, re, sqlite3, tempfile
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone, timedelta, date
from hashlib import sha256
from math import isfinite
from pathlib import Path
from types import SimpleNamespace
import backtest_scottish_leagues as sc
import prospective_challenger as paired
import paper_predictions as paper
import research_challenger_check as check
import backtest_poisson_v1 as v1
import backtest_poisson_v2 as v2
ROOT=Path(__file__).resolve().parent
DIR=ROOT/'data'/'league_research'/'scotland'
DB=ROOT/'data'/'real_football.db'
TRIAL=DIR/'paper_forecasts.db'
NAMES=('league','hybrid_v2','challenger')
MARKETS=('over15','home_win','draw','away_win','double_1x','double_x2')
HASHES={**paired.HASHES,'backtest_scottish_leagues.py':'5cce29acf04d572c97efdb82a093885e1c1048d4bf3bfb8c655abda321ac91d1','stage_scottish_history.py':'dd8f0fe126f5aa46d7e141d8687df78a2ee47dae7ff03e96862cfaf75373889c'}
IDENTITIES={('Scotland','sr:category:22',name,tid):div for div,(_,name,tid) in sc.stage.DIVS.items()}
SCHEMA='CREATE TABLE IF NOT EXISTS forecasts(event_id TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL, payload_sha256 TEXT NOT NULL)'

def digest(b):return sha256(b).hexdigest()
def packed(obj):return json.dumps(obj,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':'))
def verify_sources():
    for name,expected in HASHES.items():
        if digest((ROOT/name).read_bytes())!=expected:raise ValueError('Frozen dependency changed: '+name)
    return {**HASHES,**{name:digest((ROOT/name).read_bytes()) for name in ('prospective_challenger.py','refresh_history_safe.py','scottish_paper_trial.py')}}

def existing(path):
    if not path.exists():return set()
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as con:
        con.execute('PRAGMA query_only=ON')
        out=set()
        for eid,payload,h in con.execute('SELECT event_id,payload,payload_sha256 FROM forecasts'):
            if digest(payload.encode())!=h or json.loads(payload)['event_id']!=eid:raise ValueError('Trial record integrity failure')
            out.add(eid)
        return out

def preview(con,model,identity,rows,now,cutoff,age,old,meta):
    if now.date()!=cutoff:raise ValueError('Fixed stage is not current UTC day; do not record stale history')
    hist,dyn=paired.states(rows,model,cutoff)
    counts=Counter(); out=[]; seen=set()
    for eid,h,a,raw,k,updated in con.execute('''SELECT event_id,home_team,away_team,raw_json,kickoff_utc,updated_at FROM fixtures
        WHERE status='not start' AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?) ORDER BY event_id''',(now.isoformat(),now.isoformat(),f'-{age} minutes',now.isoformat())):
        div=IDENTITIES.get(identity.fixture_identity(raw))
        if div is None:continue
        counts['fresh Scottish fixtures']+=1
        if not eid or eid in seen:raise ValueError('Missing/duplicate event identity')
        seen.add(eid)
        if eid in old:counts['already recorded']+=1;continue
        start,up=paper.utc(k),paper.utc(updated)
        if not start or not up or not start>now or not now-timedelta(minutes=age)<=up<=now:raise ValueError('Invalid timestamps')
        ch,ca=sc.ALIASES[div].get(h),sc.ALIASES[div].get(a)
        if not ch or not ca or ch==ca:counts['alias review']+=1;print('ALIAS REVIEW:',div,h,a);continue
        pred=check.predict(hist[div],dyn[div],ch,ca,model)
        if pred is None:counts['insufficient history']+=1;continue
        p,q,b=pred
        if p[0]!=q[0] or any(len(z)!=6 or any(not isfinite(x) or not 0<=x<=1 for x in z) or abs(sum(z[1:4])-1)>1e-9 for z in (p,q,b)):raise ValueError('Invalid model probabilities')
        out.append(dict(event_id=eid,division=div,home=h,away=a,canonical_home=ch,canonical_away=ca,kickoff_utc=start.isoformat(),predicted_at_utc=now.isoformat(),fixture_updated_at=up.isoformat(),fixture_sha256=digest(raw.encode()),history_cutoff=cutoff.isoformat(),metadata=meta,probabilities={n:dict(zip(MARKETS,z)) for n,z in zip(NAMES,(b,p,q))}))
        counts['new trial fixtures']+=1
        print(div,h,'vs',a,'| three model forecasts prepared')
    return out,counts

def record(path,out,now,age):
    if not out:return 0
    if any(paper.utc(r['kickoff_utc'])<=now or paper.utc(r['fixture_updated_at'])<now-timedelta(minutes=age) or paper.utc(r['predicted_at_utc'])>now or r['history_cutoff']!=now.date().isoformat() for r in out):raise ValueError('Trial snapshot expired')
    with closing(sqlite3.connect(path,timeout=15)) as con:
        con.execute('BEGIN IMMEDIATE')
        try:
            con.execute(SCHEMA)
            for row in out:
                payload=packed(row)
                con.execute('INSERT INTO forecasts VALUES(?,?,?)',(row['event_id'],payload,digest(payload.encode())))
            con.commit()
        except BaseException:
            con.rollback();raise
    return len(out)

def self_test():
    # Real research functions with a substitute production probability adapter.
    model=SimpleNamespace(_HybridHistory=v1.History,MIN_HISTORY_MATCHES=5,HOME_ADVANTAGE_MULT_HOME=1.18,HOME_ADVANTAGE_MULT_AWAY=.95,PROB_FLOOR=.01,PROB_CAP=.95,_frozen_blend=lambda p,b:((p[0]+b[0])/2,*p[1:]),_probabilities=lambda h,a:tuple(v2.coherent(h,a)[i] for i in (0,1,3)))
    now=datetime(2026,12,15,9,tzinfo=timezone.utc);cutoff=now.date()
    rows=[(cutoff-timedelta(days=i),'SC1','Dunfermline','Morton',2,1) for i in range(6,0,-1)]
    ident=SimpleNamespace(fixture_identity=lambda raw:tuple(json.loads(raw)))
    raw=packed(['Scotland','sr:category:22','Championship','sr:tournament:206'])
    with tempfile.TemporaryDirectory() as tmp:
        db=Path(tmp)/'source.db';trial=Path(tmp)/'trial.db'
        with closing(sqlite3.connect(db)) as con:
            con.execute('CREATE TABLE fixtures(event_id TEXT,home_team TEXT,away_team TEXT,raw_json TEXT,kickoff_utc TEXT,updated_at TEXT,status TEXT)')
            for eid,start,up,h in [('good',now+timedelta(hours=2),now,'Dunfermline Athletic FC'),('past',now-timedelta(hours=1),now,'Dunfermline Athletic FC'),('stale',now+timedelta(hours=2),now-timedelta(hours=1),'Dunfermline Athletic FC'),('unknown',now+timedelta(hours=2),now,'Unknown')]:
                con.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?)',(eid,h,'Greenock Morton FC',raw,start.isoformat(),up.isoformat(),'not start'))
            con.commit()
        before=digest(db.read_bytes())
        with closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)) as con:
            con.execute('PRAGMA query_only=ON');out,c=preview(con,model,ident,rows,now,cutoff,30,set(),{})
            assert len(out)==1 and c['alias review']==1 and out[0]['event_id']=='good'
            assert out[0]['probabilities']['hybrid_v2']['over15']==out[0]['probabilities']['challenger']['over15']
            assert record(trial,out,now,30)==1 and existing(trial)=={'good'}
            again,c=preview(con,model,ident,rows,now,cutoff,30,existing(trial),{})
            assert not again and c['already recorded']==1
            for test_rows,test_now in ((out,now+timedelta(hours=3)),(out,now)):
                try:record(trial,test_rows,test_now,30)
                except (ValueError,sqlite3.IntegrityError):pass
                else:raise AssertionError('Expected rejection')
            try:preview(con,model,ident,rows,now+timedelta(days=1),cutoff,30,set(),{})
            except ValueError:pass
            else:raise AssertionError('Expected cutoff rejection')
        assert digest(db.read_bytes())==before and existing(trial)=={'good'}
    print('Tests passed: exact division and aliases, stale/past exclusion, O15 parity, cutoff, duplicate prevention, isolated database and source hash preservation.')

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--self-test',action='store_true');ap.add_argument('--stage');ap.add_argument('--record',action='store_true');a=ap.parse_args()
    if a.self_test:self_test();return
    if not a.stage or not re.fullmatch(r'\d{8}_\d{6}_\d{6}',a.stage):ap.error('Supply --stage with the verified directory ID')
    hashes=verify_sources()
    from src import model,fixture_identity as identity
    if model.MODEL_VERSION!='hybrid_v2':raise ValueError('Unexpected production version')
    rows,m,cutoff=sc.load(DIR/a.stage)
    now=datetime.now(timezone.utc); staged=paper.utc(m['staged_at_utc'])
    if not staged or staged>now or staged.date()!=cutoff:raise ValueError('Invalid stage timestamp')
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=age<=1440:raise ValueError('Invalid freshness limit')
    meta={'stage':a.stage,'stage_manifest_sha256':digest((DIR/a.stage/'manifest.json').read_bytes()),'history_sha256':digest(repr(rows).encode()),'sources':hashes}
    with closing(sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as con:
        con.execute('PRAGMA query_only=ON');con.execute('BEGIN')
        out,c=preview(con,model,identity,rows,now,cutoff,age,existing(TRIAL),meta)
    print('Stage:',a.stage,'| history:',len(rows),'| snapshot:',now.isoformat(),'| counts:',dict(c))
    print('New fixtures:',len(out),'| forecasts:',len(out)*3,'| market observations:',len(out)*18)
    if not a.record:print('PREVIEW ONLY. No files or production database changed.');return
    if verify_sources()!=hashes:raise ValueError('Sources changed during preview')
    if digest((DIR/a.stage/'manifest.json').read_bytes())!=meta['stage_manifest_sha256']:raise ValueError('Stage changed')
    n=record(TRIAL,out,datetime.now(timezone.utc),age)
    print('Recorded new trial fixtures:',n,'| total:',len(existing(TRIAL)),'| separate database:',TRIAL)
    print('No grades, production imports, booking or production model modifications.')
if __name__=='__main__':
    try:main()
    except Exception as exc:raise SystemExit(f'STOPPED: {exc}')
