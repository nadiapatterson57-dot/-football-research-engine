"""Isolated Scottish lower-division chronological backtest. No SQLite writes or network."""
import sys
sys.dont_write_bytecode = True
import argparse, json, re
from collections import Counter, defaultdict
from datetime import date, datetime, timezone, timedelta
from itertools import groupby
from pathlib import Path
import stage_scottish_history as stage
import refresh_history_safe as refresh
import research_challenger_check as check
import research_models_v3 as research
import backtest_poisson_v1 as v1
import backtest_poisson_v2 as v2
ROOT=Path(__file__).resolve().parent
START=date(2025,7,1); SPLIT=date(2026,7,1)
EXPECTED={'2425':{'SC1':180,'SC2':180,'SC3':180},'2526':{'SC1':180,'SC2':180,'SC3':180},'2627':{'SC1':88,'SC2':89,'SC3':83}}
# Proposed exact provider -> CSV identities, separate by division; no fuzzy matching.
ALIASES={
'SC1':{'Dunfermline Athletic FC':'Dunfermline','Greenock Morton FC':'Morton','Queens Park FC':'Queens Park','Raith Rovers FC':'Raith Rvs','Arbroath FC':'Arbroath','Livingston FC':'Livingston','Partick Thistle FC':'Partick','Ayr United FC':'Ayr','Stenhousemuir FC':'Stenhousemuir','Inverness Caledonian Thistle FC':'Inverness C'},
'SC2':{'Cove Rangers FC':'Cove Rangers','East Kilbride FC':'East Kilbride','Airdrieonians FC':'Airdrie Utd','Ross County FC':'Ross County','East Fife FC':'East Fife','Hamilton Academical FC':'Hamilton','Alloa Athletic FC':'Alloa','Montrose FC':'Montrose','Queen of the South FC':'Queen of Sth','Peterhead FC':'Peterhead'},
'SC3':{'Spartans FC':'Spartans','Dumbarton FC':'Dumbarton','Edinburgh City FC':'Edinburgh City','Stranraer FC':'Stranraer','Elgin City FC':'Elgin','Forfar Athletic FC':'Forfar','Kelty Hearts FC':'Kelty Hearts','Clyde FC':'Clyde','Stirling Albion FC':'Stirling','Annan Athletic FC':'Annan Athletic'}}
NAMES=('league','hybrid_v2','challenger')

def load(folder):
    m=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
    cutoff=date.fromisoformat(m['cutoff'])
    if cutoff!=date(2026,12,15):raise ValueError('Unexpected fixed staging cutoff')
    if set(m['seasons'])!=set(EXPECTED):raise ValueError('Unexpected seasons')
    result=[]; seen=set()
    for season, expected in EXPECTED.items():
        e=m['seasons'][season]; blob=(folder/(season+'.zip')).read_bytes()
        if e['source_url']!=f'{refresh.BASE}/{season}/data.zip' or refresh.digest(blob)!=e['archive_sha256']:raise ValueError('Archive provenance mismatch: '+season)
        files,rows,reports=stage.validate(blob,season,cutoff)
        if reports!=e['reports']:raise ValueError('Staged report mismatch: '+season)
        for div,rs in rows.items():
            if len(rs)!=expected[div] or reports[div]['skips']:raise ValueError('Unexpected staged row count or skips')
            if (folder/f'{div}_{season}.csv').read_bytes()!=files[div]:raise ValueError('Extracted CSV differs from archived source')
            for ds,h,a,hg,ag,_,_ in rs:
                key=(ds,div,h,a)
                if key in seen:raise ValueError('Cross-season duplicate')
                seen.add(key);result.append((date.fromisoformat(ds),div,h,a,hg,ag))
    return sorted(result),m,cutoff

def walk(rows,model,cutoff):
    hist=defaultdict(model._HybridHistory); dyn=defaultdict(research.Dynamic)
    scores={phase:defaultdict(lambda:{n:v1.Evaluation() for n in NAMES}) for phase in ('2025/26','2026/27')}
    observations=[]; last=None
    for day,items in groupby(rows,key=lambda r:r[0]):
        if last is not None and day<=last:raise ValueError('Unsorted data')
        last=day
        if day>=cutoff:break
        batch=list(items)
        if day>=START:
            phase='2025/26' if day<SPLIT else '2026/27'
            for _,div,h,a,hg,ag in batch:
                es=scores[phase][div]
                for e in es.values():e.target+=1
                pred=check.predict(hist[div],dyn[div],h,a,model)
                if pred is None:continue
                p,q,b=pred;y=v1.outcomes(hg,ag)
                assert p[0]==q[0]
                for n,prob in zip(NAMES,(b,p,q)):es[n].add(prob,b,y)
                observations.append((day,div,h,a,p,q,b))
        groups=defaultdict(list)
        for row in batch:
            _,div,h,a,hg,ag=row;hist[div].add(h,a,hg,ag);groups[div].append(row)
        for div,group in groups.items():dyn[div].update_day(group)
    return scores,observations,hist

def fixture_report(m,hist,model):
    total=eligible=0; seen=set()
    print('\nSTAGED FIXTURE IDENTITY REVIEW (not fresh/live validation)')
    for div, fixtures in sorted(m['fixtures'].items()):
        if div not in ALIASES:raise ValueError('Unknown division')
        for eid,h,a,k in fixtures:
            if eid in seen:raise ValueError('Duplicate fixture ID')
            seen.add(eid);total+=1
            ch,ca=ALIASES[div].get(h),ALIASES[div].get(a)
            hn=hist[div].teams.get(ch,[0])[0];an=hist[div].teams.get(ca,[0])[0]
            ok=bool(ch and ca and ch!=ca and min(hn,an)>=model.MIN_HISTORY_MATCHES and hist[div].goals>0)
            eligible+=ok
            print(f'{div} {h} -> {ch or "UNMAPPED"} ({hn}) | {a} -> {ca or "UNMAPPED"} ({an}) | {"history gate passed" if ok else "REVIEW"}')
    print(f'Proposed mapped history eligibility: {eligible}/{total}; not production coverage or live eligibility.')
    return eligible,total

def report(scores):
    for phase,divisions in scores.items():
        print('\n'+phase+' | fixed models; prior-day history only')
        print('DIV  MODEL           SCORED/TARGET  O15 BRIER   O15 LOSS   O15 ECE   1X2 BRIER   1X2 LOSS   1X2 ACC')
        for div,es in sorted(divisions.items()):
            ref=es['hybrid_v2']
            if any((e.n,e.target)!=(ref.n,ref.target) for e in es.values()):raise ValueError('Sample mismatch')
            for name,e in es.items():
                n=e.n
                if not n:print(div,name,0,'/',e.target,'N/A');continue
                s=e.model[0]
                print(f'{div:4} {name:15} {n:4}/{e.target:<4} {s.brier():.6f}    {s.logloss():.6f}   {research.ece(s):.6f}   {e.multi_sq/n:.6f}    {e.multi_loss/n:.6f}   {e.multi_hits/n:.2%}')
        print('Pooled (match-weighted) metrics:')
        for name in NAMES:
            es=[x[name] for x in divisions.values()];n=sum(e.n for e in es);target=sum(e.target for e in es)
            if n:print(f'{name:15} {n}/{target} | O15 Brier {sum(e.model[0].sq for e in es)/n:.6f} loss {sum(e.model[0].loss for e in es)/n:.6f} | 1X2 Brier {sum(e.multi_sq for e in es)/n:.6f} loss {sum(e.multi_loss for e in es)/n:.6f} acc {sum(e.multi_hits for e in es)/n:.2%}')

def self_test(model):
    train=[(START-timedelta(days=i),'SC1','A','B',2,1) for i in range(6,0,-1)]
    day=[(START,'SC1','A','B',3,0),(START,'SC1','B','A',1,0),(START,'SC2','A','B',3,0)]
    cutoff=START+timedelta(days=1)
    s,obs,h=walk(train+day+[(cutoff,'SC1','A','B',99,0)],model,cutoff)
    changed=[(*r[:4],0,3) for r in day]
    _,other,_=walk(train+changed,model,cutoff)
    assert obs==other and len(obs)==2
    assert all(e.n==2 and e.target==2 for e in s['2025/26']['SC1'].values())
    assert all(e.n==0 and e.target==1 for e in s['2025/26']['SC2'].values())
    assert h['SC1'].played==8 and h['SC2'].played==1
    assert all(x[4][0]==x[5][0] for x in obs)
    assert all(len(set(m.values()))==len(m) for m in ALIASES.values())
    print('Scottish tests passed: same-day isolation, division isolation, cutoff, matched samples, O15 parity, explicit aliases.')

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--self-test',action='store_true');ap.add_argument('--stage');a=ap.parse_args()
    from src import model
    for filename,want in check.HASHES.items():
        if refresh.digest((ROOT/filename).read_bytes())!=want:raise ValueError('Changed frozen source: '+filename)
    if model.MODEL_VERSION!='hybrid_v2':raise ValueError('Wrong production version')
    self_test(model)
    if a.self_test:return
    if not a.stage or not re.fullmatch(r'\d{8}_\d{6}_\d{6}',a.stage):ap.error('Supply --stage with staged directory ID')
    rows,m,cutoff=load(ROOT/'data'/'league_research'/'scotland'/a.stage)
    print('Verified staged rows:',len(rows),'| cutoff:',cutoff,'| stage:',a.stage)
    print('Source SHA256:',refresh.digest(Path(__file__).read_bytes()))
    s,obs,hist=walk(rows,model,cutoff);report(s);fixture_report(m,hist,model)
    print('Exploratory retrospective transfer check. No automatic league approval or model promotion. No DB access, network, grades or booking.')
if __name__=='__main__':
    try:main()
    except Exception as exc:raise SystemExit(f'STOPPED: {exc}')
