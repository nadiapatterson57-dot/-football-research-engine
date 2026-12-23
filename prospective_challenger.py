"""Frozen V2 versus V3 paired forecasts. Offline; preview by default.
--record appends two explicitly labelled six-market cohorts per eligible event.
No production model changes, provider requests, result approvals or booking.
--report uses only matched, consistently graded pairs with stored human evidence.
"""
import sys
sys.dont_write_bytecode = True
import argparse, json, sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from itertools import groupby
from math import isfinite, log
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import paper_predictions as paper
import paper_dashboard as dashboard
import research_challenger_check as challenger
import research_models_v3 as research
import backtest_poisson_v1 as v1
import backtest_poisson_v2 as v2

ROOT = Path(__file__).resolve().parent
DB = ROOT/'data'/'real_football.db'
BASE, CHALL = 'hybrid_v2_paired', 'challenger_v3_paired'
VERSIONS = (BASE, CHALL)
MARKETS = tuple(m[0] for m in paper.MARKETS)
AGE = 30
HASHES = {**challenger.HASHES, 'research_challenger_check.py':'0696b0c8c1dddc9fd8b276a336a010af11a18499604fb04505d22ead98de7a1b', 'paper_predictions.py':'b7324fd7ec4de6031dce9085cb18c8766685d0c0037fa4972d350a7f21fc0c56'}

def now_utc(): return datetime.now(timezone.utc)
def digest(path): return sha256(path.read_bytes()).hexdigest()
def source_hashes():
    for name,expected in HASHES.items():
        if digest(ROOT/name)!=expected: raise RuntimeError('Frozen dependency changed: '+name)
    return (HASHES['src/model.py'],sha256(json.dumps({**HASHES,'prospective_challenger.py':digest(Path(__file__))},sort_keys=True).encode()).hexdigest(),HASHES['src/fixture_identity.py'],HASHES['src/team_aliases.py'])

def states(rows, model, cutoff):
    hist=defaultdict(model._HybridHistory); dyn=defaultdict(research.Dynamic); last=None
    for day,items in groupby(rows,key=lambda r:r[0]):
        if day>=cutoff or (last is not None and day<=last): raise RuntimeError('Invalid prior history date/order')
        last=day; groups=defaultdict(list)
        for r in items:
            _,c,h,a,hg,ag=r; hist[c].add(h,a,hg,ag); groups[c].append(r)
        for c,rs in groups.items(): dyn[c].update_day(rs)
    return hist,dyn

def existing(con):
    groups=defaultdict(set)
    for eid,ver,m in paper.keys(con):
        if ver in VERSIONS: groups[eid].add((ver,m))
    expected={(v,m) for v in VERSIONS for m in MARKETS}
    if any(s!=expected for s in groups.values()): raise RuntimeError('Incomplete existing paired cohort: review database')
    return set(groups)

def collect(con,model,identity,now,hashes):
    if model.MODEL_VERSION!='hybrid_v2': raise RuntimeError('Unexpected production model')
    old=existing(con); counts=Counter(); out=[]
    supported={v for m in identity.COUNTRY_LEAGUES.values() for v in m.values()}
    rows,audit=model._load_prior_rows(con,identity.canonical_history_team,supported,now.date())
    hist,dyn=states(rows,model,now.date()); hd=sha256(repr(rows).encode()).hexdigest()
    seen=set()
    for x in model._analyse_at(con,now,AGE):
        counts[x['status']]+=1
        if x['status']!='modelled': continue
        eid=x['event_id']
        if eid in seen: raise RuntimeError('Duplicate event in production snapshot')
        seen.add(eid)
        if eid in old: counts['already paired']+=1; continue
        f=con.execute('SELECT kickoff_utc,updated_at,raw_json,status FROM fixtures WHERE event_id=?',(eid,)).fetchone()
        if not f: raise RuntimeError('Missing fixture')
        start,updated,raw,status=f; st,up=paper.utc(start),paper.utc(updated)
        if status!='not start' or not st or st<=now or not up or not now-timedelta(minutes=AGE)<=up<=now: raise RuntimeError('Invalid fixture timestamp/status')
        c=identity.fixture_history_competition(raw); _,cat,_,tour=identity.fixture_identity(raw)
        if not c or not cat or not tour: raise RuntimeError('Missing canonical identity')
        h,a=(identity.canonical_history_team(c,model.resolve_team(t)) for t in (x['home'],x['away']))
        if h==a: raise RuntimeError('Self match')
        result=challenger.predict(hist[c],dyn[c],h,a,model)
        if result is None: raise RuntimeError('Production/research eligibility disagreement')
        p,q,_=result; probs=x['probabilities']
        live=(probs['over15'],probs['home_win'],1-probs['home_win']-probs['away_win'],probs['away_win'],probs['double_1x'],probs['double_x2'])
        if any(abs(a-b)>1e-12 for a,b in zip(p,live)) or p[0]!=q[0]: raise RuntimeError('Production baseline or O15 parity failure')
        groups={'over15':paper.price_snapshot(con,eid,'Over/Under',('Over 1.5','Under 1.5'),now,AGE),'1x2':paper.price_snapshot(con,eid,'1X2',('Home','Draw','Away'),now,AGE)}
        for g,prices in groups.items():
            if prices:
                mp=probs['_market'][g]
                if set(mp)!=set(prices) or any(abs(mp[k]-v[0])>1e-12 for k,v in prices.items()): raise RuntimeError('Price parity failure')
        for version,vec,mh in ((BASE,p,hashes[0]),(CHALL,q,hashes[1])):
            if len(vec)!=6 or not all(isfinite(z) and 0<=z<=1 for z in vec) or abs(sum(vec[1:4])-1)>1e-9: raise RuntimeError('Invalid forecast')
            for i,(m,_,sel,g) in enumerate(paper.MARKETS):
                mp,odds,cap=groups.get(g,{}).get(sel,(None,None,None))
                out.append((eid,version,m,sel,vec[i],mp,odds,cap,x['competition'],c,cat,tour,x['home'],x['away'],h,a,st.isoformat(),now.isoformat(),now.date().isoformat(),updated,sha256(raw.encode()).hexdigest(),mh,hashes[2],hashes[3],hd,'Paired research forecast; same snapshot; no production change.'))
        counts['new pairs']+=1
    print('History:',len(rows),'| audit:',dict(audit),'| SHA256:',hd)
    print('Snapshot UTC:',now.isoformat(),'| freshness limit:',AGE,'minutes | counts:',dict(counts))
    return out

def record(con,rows,now):
    if not con.in_transaction: raise RuntimeError('Transaction required')
    if any(paper.utc(r[16])<=now or paper.utc(r[19])<now-timedelta(minutes=AGE) or paper.utc(r[17]).date()!=now.date() or (r[7] is not None and paper.utc(r[7])<now-timedelta(minutes=AGE)) for r in rows): raise RuntimeError('Snapshot expired or UTC cutoff changed; refresh and retry')
    paper.insert(con,rows,now)

def backup(db,now):
    path=db.with_name('real_football_pre_paired_'+now.strftime('%Y%m%d_%H%M%S_%f')+'.db')
    if path.exists(): raise RuntimeError('Backup collision')
    try:
        with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(path)) as dst:
            src.backup(dst)
            if dst.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise RuntimeError('Backup integrity failed')
    except Exception:
        path.unlink(missing_ok=True); raise
    return path

def evidence(con,eid,ver,rs):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_grade_evidence'").fetchone(): return None
    r=con.execute('SELECT approval_json,graded_at_utc FROM paper_grade_evidence WHERE event_id=? AND model_version=?',(eid,ver)).fetchone()
    if not r:return None
    a=json.loads(r[0]); f=rs[0]
    if a.get('confirmed_final_and_identity') is not True or a.get('event_id')!=eid or a.get('model_version')!=ver or any(a.get(k)!=f[k] for k in ('competition_key','canonical_home','canonical_away','kickoff_utc','result_event_id')) or any(t['graded_at_utc']!=r[1] for t in rs): return None
    hg,ag=a.get('home_goals'),a.get('away_goals')
    if type(hg)is not int or type(ag)is not int or min(hg,ag)<0:return None
    y=v1.outcomes(hg,ag)
    if any((t['result']=='win')!=bool(y[MARKETS.index(t['market'])]) for t in rs): return None
    return (a['result_event_id'],hg,ag)

def report(con,now):
    groups=defaultdict(lambda:defaultdict(list)); counts=Counter(); ev={v:v1.Evaluation() for v in VERSIONS}; bycomp=defaultdict(list)
    market_ev={v:v1.Evaluation() for v in VERSIONS}; market_n=0
    for r in con.execute('SELECT '+','.join(dashboard.FIELDS)+' FROM paper_predictions WHERE model_version IN (?,?)',VERSIONS):
        d=dict(zip(dashboard.FIELDS,r));groups[d['event_id']][d['model_version']].append(d)
    for eid,g in groups.items():
        if set(g)!=set(VERSIONS): counts['incomplete pair']+=1;continue
        a,b=(g[v] for v in VERSIONS); sa,sb=(dashboard.validate_group(rs,now) for rs in (a,b))
        if sa.startswith('Review') or sb.startswith('Review'):counts['invalid pair']+=1;continue
        aa,bb=({r['market']:r for r in rs} for rs in (a,b))
        shared=('competition_key','canonical_home','canonical_away','kickoff_utc','predicted_at_utc','history_cutoff','identity_sha256','aliases_sha256','history_sha256','market_probability','odds','odds_captured_at')
        if any(aa[m][k]!=bb[m][k] for m in MARKETS for k in shared) or aa['over15']['predicted_prob']!=bb['over15']['predicted_prob']:counts['snapshot mismatch']+=1;continue
        if sa=='Scheduled future' and sb==sa:counts['scheduled future']+=1;continue
        if sa!='Recorded grades (not independently verified)' or sb!=sa:counts['awaiting both grades']+=1;continue
        ea,eb=(evidence(con,eid,v,g[v]) for v in VERSIONS)
        if ea is None or ea!=eb:counts['missing/conflicting human evidence']+=1;continue
        y=v1.outcomes(ea[1],ea[2]); p,q=(tuple(d[m]['predicted_prob'] for m in MARKETS) for d in (aa,bb))
        for v,vec in zip(VERSIONS,(p,q)):ev[v].add(vec,p,y)
        k=y[1:4].index(1)+1;bycomp[a[0]['competition_key']].append(log(max(v1.EPS,p[k]))-log(max(v1.EPS,q[k])))
        # matched bookmaker 1X2 only, identical quotes for both models
        if all(dashboard.valid_price(aa[m]) for m in MARKETS[1:4]):
            mp=tuple(aa[m]['market_probability'] for m in MARKETS[1:4])
            if abs(sum(mp)-1)<1e-9:
                bench=(p[0],*mp,mp[0]+mp[1],mp[1]+mp[2])
                for v,vec in zip(VERSIONS,(p,q)):market_ev[v].add(vec,bench,y)
                market_n+=1
        counts['paired grades']+=1
    print('Pairs:',len(groups),'| status:',dict(counts))
    n=counts['paired grades']
    if not n:print('No matched evidence-backed grades; performance N/A.');return counts
    for v,s in ev.items():print(v,'| N',n,'| 1X2 Brier',f'{s.multi_sq/n:.6f}','| log loss',f'{s.multi_loss/n:.6f}','| accuracy',f'{s.multi_hits/n:.2%}')
    print('Paired log loss difference (challenger minus baseline):',f'{(ev[CHALL].multi_loss-ev[BASE].multi_loss)/n:+.6f}')
    print('Matched bookmaker 1X2 sample:',market_n)
    if market_n:
        for v,s in market_ev.items():print(v,'model loss',f'{s.multi_loss/market_n:.6f}','bookmaker loss',f'{s.base_multi_loss/market_n:.6f}')
    for c,ls in sorted(bycomp.items()):print(c,'N',len(ls),'loss difference',f'{sum(ls)/len(ls):+.6f}')
    print('Stored human evidence checked for consistency only; no independent verification or promotion decision.')
    return counts

def self_test():
    # Use actual research functions and frozen History implementation, with a substitute production probability adapter.
    t=datetime(2026,12,15,12,tzinfo=timezone.utc); start=(t+timedelta(hours=4)).isoformat(); updated=(t-timedelta(minutes=5)).isoformat()
    train=[(t.date()-timedelta(days=i),'T','A','B',2,i%2) for i in range(6,0,-1)]
    def probs(h,a):
        q=v2.coherent(h,a);return q[0],q[1],q[3]
    model=SimpleNamespace(MODEL_VERSION='hybrid_v2',_HybridHistory=v1.History,MIN_HISTORY_MATCHES=5,HOME_ADVANTAGE_MULT_HOME=1.18,HOME_ADVANTAGE_MULT_AWAY=.95,PROB_FLOOR=.01,PROB_CAP=.95,_probabilities=probs,_frozen_blend=lambda p,b:((p[0]+b[0])/2,*p[1:]),resolve_team=lambda t:t,_load_prior_rows=lambda *args:(train,{}))
    ident=SimpleNamespace(COUNTRY_LEAGUES={'X':{'Y':'T'}},canonical_history_team=lambda c,t:t,fixture_history_competition=lambda r:'T',fixture_identity=lambda r:('X','cat','Y','tour'))
    h,d=states(train,model,t.date()); p,q,_=challenger.predict(h['T'],d['T'],'A','B',model)
    pr=dict(zip(MARKETS,p));pr['_market']={'over15':{},'1x2':{}}
    model._analyse_at=lambda *args:[dict(event_id='e',home='A',away='B',competition='T',status='modelled',probabilities=pr)]
    with TemporaryDirectory() as tmp,closing(sqlite3.connect(Path(tmp)/'test.db')) as con:
        con.executescript('CREATE TABLE fixtures(event_id,kickoff_utc,updated_at,raw_json,status); CREATE TABLE odds(event_id,market,selection,odds,captured_at);'+paper.SCHEMA)
        con.execute('INSERT INTO fixtures VALUES(?,?,?,?,?)',('e',start,updated,'{}','not start'));con.commit()
        hashes=('m','c','i','a'); rows=collect(con,model,ident,t,hashes);assert len(rows)==12
        assert rows[0][4]==rows[6][4] and rows[0][17]==rows[6][17]
        old=list(rows[0]);old[1]='hybrid_v2';paper.insert(con,[old],t);con.commit()
        con.execute('BEGIN IMMEDIATE'); saved=backup(Path(tmp)/'test.db',t)
        with closing(sqlite3.connect(saved)) as copy:
            assert copy.execute('SELECT COUNT(*) FROM paper_predictions').fetchone()[0]==1
        record(con,rows,t);con.commit()
        assert con.execute('SELECT COUNT(*) FROM paper_predictions').fetchone()[0]==13
        assert collect(con,model,ident,t,hashes)==[] and report(con,t)['scheduled future']==1
        con.execute('BEGIN IMMEDIATE')
        try:record(con,rows,t+timedelta(hours=5))
        except RuntimeError:pass
        else:raise AssertionError('Expired forecast accepted')
        con.rollback(); assert con.execute('SELECT COUNT(*) FROM paper_predictions').fetchone()[0]==13
        # Build synthetic manually reviewed grades; require both evidence records.
        gtime=(t+timedelta(hours=7)).isoformat(); outcomes=v1.outcomes(2,1)
        con.execute('CREATE TABLE paper_grade_evidence(event_id,model_version,approval_json,graded_at_utc)')
        for ver in VERSIONS:
            for m,y in zip(MARKETS,outcomes):con.execute('UPDATE paper_predictions SET result=?,graded_at_utc=?,result_event_id=? WHERE event_id=? AND model_version=? AND market=?',('win' if y else 'loss',gtime,'r','e',ver,m))
            a=dict(confirmed_final_and_identity=True,event_id='e',model_version=ver,competition_key='T',canonical_home='A',canonical_away='B',kickoff_utc=start,result_event_id='r',home_goals=2,away_goals=1)
            con.execute('INSERT INTO paper_grade_evidence VALUES(?,?,?,?)',('e',ver,json.dumps(a),gtime))
        assert report(con,t+timedelta(hours=8))['paired grades']==1
        con.execute('DELETE FROM paper_grade_evidence WHERE model_version=?',(CHALL,));assert report(con,t+timedelta(hours=8))['missing/conflicting human evidence']==1
        con.rollback(); assert con.execute("SELECT COUNT(*) FROM paper_predictions WHERE model_version='hybrid_v2'").fetchone()[0]==1
    try:states(train+[(t.date(),'T','A','B',10,0)],model,t.date())
    except RuntimeError:pass
    else:raise AssertionError('Same-day result accepted')
    print('Tests passed: paired snapshot, production parity adapter, no backdating, duplicate prevention, original row preservation, matched grade evidence, backup, cutoff.')

def main():
    ap=argparse.ArgumentParser(description=__doc__);g=ap.add_mutually_exclusive_group();g.add_argument('--self-test',action='store_true');g.add_argument('--record',action='store_true');g.add_argument('--report',action='store_true');args=ap.parse_args()
    if args.self_test:self_test();return
    if args.report:
        with closing(sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True)) as con:
            con.execute('PRAGMA query_only=ON');con.execute('BEGIN');report(con,now_utc())
        return
    hashes=source_hashes()
    from src import model,fixture_identity as identity
    with closing(sqlite3.connect(DB.resolve().as_uri()+'?mode='+('rw' if args.record else 'ro'),uri=True,timeout=15)) as con:
        if not args.record:con.execute('PRAGMA query_only=ON')
        con.execute('BEGIN IMMEDIATE' if args.record else 'BEGIN');now=now_utc();rows=collect(con,model,identity,now,hashes)
        print('New paired fixtures:',len(rows)//12,'| new observations:',len(rows))
        if source_hashes()!=hashes:raise RuntimeError('Source changed during collection')
        if args.record and rows:
            path=backup(DB,now);print('Verified backup:',path)
            record(con,rows,now_utc());con.commit();print('RECORDED paired research observations:',len(rows),'| existing production forecasts unchanged')
        elif args.record:print('No new pairs; no writes. Refresh fixtures if snapshots are stale.')
        else:print('PREVIEW ONLY. No writes. Refresh fixtures if snapshots are stale.')

if __name__=='__main__':main()
