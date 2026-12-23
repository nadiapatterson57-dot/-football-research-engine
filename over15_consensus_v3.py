"""Over 1.5 consensus research add-on. Requires existing V2 and V4 dashboard.
No production selection changes. Prior-day training; independent prospective paper records.
"""
import argparse,json,sqlite3,threading,time
from collections import Counter,defaultdict
from contextlib import closing
from datetime import datetime,timedelta
from hashlib import sha256
from itertools import groupby
from html import escape
from math import sqrt
from pathlib import Path
import over15_intelligence_v2 as v
ROOT=Path(__file__).resolve().parent
VERSION="over15-consensus-1"
UTC,WAT=v.UTC,v.WAT
THRESHOLDS=(.70,.75,.80,.85,.90)
LOCK=threading.RLock()
CACHED=None
LAST_CYCLE="Not run"
KEYS=("legacy","raw","cal","consensus","market")
LABELS=("Hybrid V2","Challenger raw","Challenger calibrated","Consensus V3","Market de-vig")
def now():return datetime.now(UTC)
def safe_json(x):return json.dumps(x,sort_keys=True,allow_nan=False)
def key_for(r):return str(r["id"])
def low_share(f):return (f["low"][1]+f["low"][2])/sum(f["low"])
def combine(f,coef,onefit):
    cal=v.calibrated(f["raw"],coef)
    if cal is None:return dict(consensus=None,one=None,zero=None,agreement=None)
    # Fixed weights, never chosen using the evaluation outcomes.
    p=.5*f["legacy"]+.5*cal
    share=low_share(f)
    q=v.calibrated(share,onefit) if onefit is not None else share
    return dict(consensus=p,one=(1-p)*q,zero=(1-p)*(1-q),
                agreement=min(f["legacy"],cal),disagreement=abs(f["legacy"]-cal))
def walk(rows,model):
    histories=defaultdict(lambda:v.History(model));train=[];one=[];tests=[];counts=Counter()
    for day,batch in groupby(rows,key=lambda r:r[0]):
        batch=list(batch)
        if day>=v.TRAIN_START:
            for _,c,h,a,hg,ag in batch:
                phase="train" if day<v.EVAL_START else "eval"
                counts[phase+" total"]+=1
                f=histories[c].features(day,h,a)
                if f is None:continue
                counts[phase+" eligible"]+=1
                y=int(hg+ag>=2)
                if phase=="train":
                    train.append((f["raw"],y))
                    if not y:one.append((low_share(f),int(hg+ag==1)))
                else:tests.append((day,c,h,a,hg,ag,f))
        for _,c,h,a,hg,ag in batch:histories[c].add(day,h,a,hg,ag)
    return histories,v.fit(train),v.fit(one),tests,counts
def state(db,stamp,force=False):
    global CACHED
    with LOCK:
        if not force and CACHED and CACHED[0]==db and CACHED[1]==stamp.date() and time.monotonic()-CACHED[2]<120:return CACHED[3]
        m,rows,audit=v.load(db,stamp);hist,coef,onefit,tests,counts=walk(rows,m)
        result=((m,rows,audit,hist,coef,tests,counts),onefit)
        CACHED=(db,stamp.date(),time.monotonic(),result)
        return result
def upcoming(db,stamp,day,s):
    base,onefit=s;coef=base[4]
    rows,holds=v.forecasts(db,stamp,day,base)
    out=[]
    for r in rows:
        x=combine(r,coef,onefit)
        if x["consensus"] is None:holds["Calibration unavailable"]+=1;continue
        out.append(dict(r,**x,v3_version=VERSION,onefit=onefit,market_spread=max(r["legacy"],r["cal"],r["market"])-min(r["legacy"],r["cal"],r["market"])))
    return out,holds

def path(root):return root/"data"/"league_research"/"over15_consensus_v3.db"
def journal(root,write=False):
    f=path(root)
    if not write and not f.exists():return None
    if write:f.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(f if write else f.resolve().as_uri()+"?mode=ro",uri=not write,timeout=20)
    if write:
        with c:
            c.execute("CREATE TABLE IF NOT EXISTS paper (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS grades (cohort TEXT, id TEXT, hg INTEGER, ag INTEGER, source TEXT, archive_sha TEXT, captured TEXT, recorded TEXT, PRIMARY KEY(cohort,id))")
    return c
def paper_rows(root):
    c=journal(root)
    if c is None:return []
    with closing(c):return [json.loads(x[0]) for x in c.execute("SELECT body FROM paper ORDER BY id")]
def observed(root):
    return [("V2",r,h,a) for r,h,a,_ in v.papers(root)]+[("V3",r,None,None) for r in paper_rows(root)]
def all_grades(root):
    c=journal(root)
    if c is None:return {}
    with closing(c):
        return {(k,e):(h,a,src,sha,cap,rec) for k,e,h,a,src,sha,cap,rec in c.execute("SELECT cohort,id,hg,ag,source,archive_sha,captured,recorded FROM grades")}
def canon(m,league,t):return m.canonical_history_team(league,m.resolve_team(t))
def event_key(m,r):
    d=datetime.fromisoformat(r["kickoff"]).astimezone(WAT).date()
    l=r["competition"]
    return d,l,canon(m,l,r["home"]),canon(m,l,r["away"])
def archive_index(root,stamp,m):
    import paper_dashboard_v4_repaired as d
    if not d.results_path(root).is_file():return {},["Awaiting existing Match Results cache"]
    index=defaultdict(list);notes=[]
    primary=d.results_primary_identity()
    with closing(d.results_open(root)) as c:
        c.execute("BEGIN")
        for season, in c.execute("SELECT DISTINCT season FROM captures WHERE error=''"):
            rec=c.execute("SELECT c.captured,c.sha,a.raw,a.season FROM captures c JOIN archives a ON c.sha=a.sha WHERE c.season=? AND c.error='' ORDER BY c.id DESC LIMIT 1",(season,)).fetchone()
            if not rec:continue
            cap,digest,raw,actual=rec
            capt=d.ts(cap)
            if capt>stamp or actual!=season or sha256(raw).hexdigest()!=digest:raise ValueError("Archive evidence integrity failed")
            rows,missing=d.results_archive_rows(raw,season,capt)
            for day,country,l,h,a,hg,ag,src in rows:
                if primary.get(l)!=country:continue
                k=(day,l,canon(m,l,h),canon(m,l,a))
                index[k].append((hg,ag,digest,capt,d.RESULTS_BASE+"/"+season+"/data.zip"))
    return index,notes
def candidate(r,m,archive,known,stamp):
    try:
        ko=datetime.fromisoformat(r["kickoff"]);cap=datetime.fromisoformat(r["captured"])
        if cap>=ko or stamp<ko+timedelta(hours=2):return None,"Pending"
        k=event_key(m,r)
        if k[2]==k[3]:return None,"Identity conflict"
        matches=archive.get(k,[])
        if len(matches)!=1:return None,"Missing/ambiguous archive match"
        h,a,digest,ac,src=matches[0]
        if ac<ko+timedelta(hours=2):return None,"Archive too early"
        prior=known.get(k)
        if prior and prior!={(h,a)}:return None,"Stored history conflict"
        return (h,a,src,digest,ac.isoformat()),"Source matched"
    except (KeyError,TypeError,ValueError):return None,"Invalid evidence"
def track(root,db,stamp,s,collect=True):
    global LAST_CYCLE
    base,onefit=s;m,rows=base[:2]
    new=0;added=0;held=Counter()
    if collect:
        with closing(journal(root,True)) as c,c:
            for day in ("today","tomorrow"):
                rs,hs=upcoming(db,stamp,day,s);held.update(hs)
                for r in rs:
                    if datetime.fromisoformat(r["kickoff"])<=now():continue
                    new+=c.execute("INSERT OR IGNORE INTO paper VALUES (?,?)",(key_for(r),safe_json(r))).rowcount
    archive,notes=archive_index(root,stamp,m)
    known=defaultdict(set)
    for day,l,h,a,hg,ag in rows:known[(day,l,h,a)].add((hg,ag))
    obs=observed(root);keys=Counter((co,event_key(m,r)) for co,r,_,_ in obs)
    # If the original provider ID remains in the fixture database, reject
    # changes to its ordered team identities, competition, or kickoff.
    from src.fixture_identity import fixture_history_competition
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True)) as fc:
        fixtures={str(e):(h,a,k,raw) for e,h,a,k,raw in fc.execute("SELECT event_id,home_team,away_team,kickoff_utc,raw_json FROM fixtures")}
    def changed(r):
        f=fixtures.get(key_for(r))
        if f is None:return False
        h,a,k,raw=f;l=r["competition"]
        try:
            return (fixture_history_competition(raw)!=l or canon(m,l,h)!=canon(m,l,r["home"]) or canon(m,l,a)!=canon(m,l,r["away"]) or datetime.fromisoformat(k.replace("Z","+00:00"))!=datetime.fromisoformat(r["kickoff"]))
        except (ValueError,TypeError,KeyError):return True
    with closing(journal(root,True)) as c,c:
        for co,r,h,a in obs:
            if h is not None:continue
            if changed(r):held["Provider fixture identity changed"]+=1;continue
            if keys[(co,event_key(m,r))]!=1:held["Duplicate forecast identity"]+=1;continue
            if c.execute("SELECT 1 FROM grades WHERE cohort=? AND id=?",(co,key_for(r))).fetchone():continue
            g,status=candidate(r,m,archive,known,stamp)
            if not g:held[status]+=1;continue
            # A dated archive match is a source-reported candidate, not official event-ID verification.
            added+=c.execute("INSERT OR IGNORE INTO grades VALUES (?,?,?,?,?,?,?,?)",(co,key_for(r),*g,stamp.isoformat())).rowcount
    LAST_CYCLE=f"New V3 paper: {new}; new source-matched grades: {added}; held: {dict(held)}; {'; '.join(notes)}"
    print(LAST_CYCLE,flush=True)
    return new,added

def evaluation(s):
    base,onefit=s;coef=base[4];tests=base[5]
    out=[]
    for d,l,h,a,hg,ag,f in tests:
        x=combine(f,coef,onefit)
        if x["consensus"] is None:continue
        out.append(dict(day=d,competition=l,home=h,away=a,hg=hg,ag=ag,**f,**x,cal=v.calibrated(f["raw"],coef)))
    return out
def fmt(p):return "N/A" if p is None else f"{p:.1%}"
def met(name,ps):
    z=v.metrics(ps)
    return (name,*([z[0],fmt(z[1]),fmt(z[2]),f"{z[3]:.6f}",f"{z[4]:.6f}"] if z else ["N/A"]*5))
def wilson(k,n):
    if not n:return None
    p=k/n;z=1.96
    return (p+z*z/(2*n)-z*sqrt(p*(1-p)/n+z*z/(4*n*n)))/(1+z*z/n)
def diagnostics(ev):
    out=[]
    for label,k in (("Hybrid V2","legacy"),("Calibrated","cal"),("Consensus","consensus"),("Both models above cutoff","agreement")):
        for t in THRESHOLDS:
            a=[r for r in ev if r[k]>=t];n=len(a)
            wins=sum(r["hg"]+r["ag"]>=2 for r in a)
            low=Counter(f'{r["hg"]}-{r["ag"]}' for r in a if r["hg"]+r["ag"]<2)
            out.append((label,fmt(t),n,fmt(wins/n) if n else "N/A",fmt(wilson(wins,n)),low["0-0"],low["1-0"],low["0-1"]))
    return out
def metric_rows(ev):
    return [met(label,[(r[k],int(r["hg"]+r["ag"]>=2)) for r in ev]) for label,k in zip(LABELS[:4],KEYS[:4])]
def one_rows(ev):
    return [met("Raw DC one goal",[(r["low"][1]+r["low"][2],int(r["hg"]+r["ag"]==1)) for r in ev]),
            met("V3 one goal",[(r["one"],int(r["hg"]+r["ag"]==1)) for r in ev])]
def report(root,db):
    s=state(db,now(),True);ev=evaluation(s)
    print("History:",len(s[0][1]),"| counts:",dict(s[0][-1]),"| one-goal conditional calibration:",s[1])
    print("Model | N | Actual | Mean P | Brier | Log loss")
    for r in metric_rows(ev)+one_rows(ev):print(" | ".join(map(str,r)))
    print("Threshold | cutoff | N | observed | Wilson lower (nominal) | 0-0 | 1-0 | 0-1")
    for r in diagnostics(ev):print(" | ".join(map(str,r)))
    print("Previously examined evaluation dates; no promotion, no historical market price evaluation.")
def page(c,day):
    import paper_dashboard_v4_repaired as d
    stamp=now();s=state(c.db,stamp);rs,held=upcoming(c.db,stamp,day,s);ev=evaluation(s)
    obs=observed(c.root);gg=all_grades(c.root);graded=[]
    # A later conflicting report does not overwrite the immutable grade.
    # Suppress it from performance until reconciled.
    archive_error=False
    try:
        archive,_=archive_index(c.root,stamp,s[0][0])
        known=defaultdict(set)
        for d0,l,h0,a0,hg,ag in s[0][1]:known[(d0,l,h0,a0)].add((hg,ag))
    except Exception:
        archive_error=True;archive={};known={}
    def conflicting(r,g):
        if not g:return False
        k=event_key(s[0][0],r)
        evidence=archive.get(k,[])
        return bool((evidence and (len(evidence)!=1 or evidence[0][:2]!=g[:2])) or (known.get(k) and known[k]!={g[:2]}))
    for co,r,h,a in obs:
        g=gg.get((co,key_for(r)))
        if h is not None:
            status="Manual attestation" if not g or ((h,a)==g[:2] and not conflicting(r,g)) else "Conflict held"
            if status=="Conflict held":h=a=None
        elif g:
            if archive_error or conflicting(r,g):h=a=None;status="Evidence review held"
            else:h,a=g[:2];status="Archive matched"
        else:status="Pending / held"
        graded.append((co,r,h,a,status))
    head=["Model","N","Actual","Mean P","Brier","Log loss"]
    html='<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Over 1.5 Consensus V3</title><style>'+d.v3.CSS+'</style></head><body><aside></aside><main class="main"><header><h1>Over 1.5 Consensus V3</h1></header>'
    t=v.table
    html+='<section class="panel"><p>Separate experimental challenger. No promotion, booking or staking. Source matches use exact competition/date/canonical ordered teams; no independent official event-ID verification. Original V2 records are read-only.</p>'
    html+=t(["Eligible historical evaluation","Today/tomorrow preview","V2 records","V3 records","Grades (source / attested)"],[(len(ev),len(rs),sum(co=="V2" for co,*_ in obs),sum(co=="V3" for co,*_ in obs),sum(h is not None for co,r,h,a,status in graded))])
    html+='<p>'+escape(LAST_CYCLE)+'</p><p><a href="/over15-intelligence?day=today">Today</a> · <a href="/over15-intelligence?day=tomorrow">Tomorrow</a> · <a href="/match-results">Match Results</a> · <a href="/">Control centre</a></p></section>'
    html+='<section class="panel"><h2>Fixture probability and risk — '+escape(day)+'</h2><p>Consensus is the fixed mean of Hybrid V2 and calibrated challenger; models share data and are not independent. One-goal and zero-goal probabilities sum with consensus to one. Market spread is disagreement, not confidence.</p>'
    html+=t(["Fixture / competition","Kickoff WAT","Hybrid V2","Calibrated","V3 O1.5","Exactly one","0 goals","Market","Spread","Over / under odds"],
        [(r["home"]+" vs "+r["away"]+" / "+r["competition"],datetime.fromisoformat(r["kickoff"]).astimezone(WAT).strftime("%d %b %H:%M"),fmt(r["legacy"]),fmt(r["cal"]),fmt(r["consensus"]),fmt(r["one"]),fmt(r["zero"]),fmt(r["market"]),fmt(r["market_spread"]),f'{r["over"]:.2f} / {r["under"]:.2f}') for r in rs])
    html+='<p>Held: '+escape(str(dict(held)))+'</p></section><section class="panel"><h2>Chronological evaluation</h2><p>2025/26 fitted; 2026/27 previously examined evaluation. Not an untouched holdout. No historical market odds test.</p>'+t(head,metric_rows(ev))+ '<h3>Exactly one goal evaluation</h3>'+t(head,one_rows(ev))
    html+='<h3>League-level evaluation</h3>'+t(['Competition']+head,[(l,*r) for l in sorted({x['competition'] for x in ev}) for r in metric_rows([x for x in ev if x['competition']==l])])
    html+='<h3>Threshold and failure diagnostics</h3>'+t(["Model","Cutoff","N","Observed","Nominal 95% Wilson lower","0-0","1-0","0-1"],diagnostics(ev))+'</section>'
    html+='<section class="panel"><h2>Prospective accuracy</h2><p>Separate cohorts; unavailable estimates are excluded per model. Cohorts may overlap in fixtures and are not independent. Date windows are kickoff dates in Nigeria. Source-matched and manual grades are identified below. No backfilled V3 forecasts.</p>'
    perf=[]
    for cohort in ("V2","V3"):
        for label,n in (("Today",1),("7 days",7),("30 days",30),("All",None)):
            cutoff=stamp.astimezone(WAT).date()-timedelta(days=n-1) if n else None
            group=[(r,h,a) for co,r,h,a,status in graded if co==cohort and h is not None and (cutoff is None or datetime.fromisoformat(r["kickoff"]).astimezone(WAT).date()>=cutoff)]
            for model,k in zip(LABELS,KEYS):
                if cohort=="V2" and k=="consensus":continue
                perf.append((cohort,label,*met(model,[(r[k],int(h+a>=2)) for r,h,a in group if r.get(k) is not None])))
    html+=t(["Cohort","Period"]+head,perf)
    html+='<h3>First observations / results</h3>'+t(["Cohort","ID","Fixture","Kickoff UTC","Recorded UTC","Hybrid V2","V3","One goal","Score / status"],
        [(co,key_for(r),r["home"]+" vs "+r["away"],r["kickoff"],r["captured"],fmt(r["legacy"]),fmt(r.get("consensus")),fmt(r.get("one")),(f"{h}-{a} · " if h is not None else "")+status) for co,r,h,a,status in sorted(graded,key=lambda z:z[1]["kickoff"],reverse=True)])+'</section></main></body></html>'
    return html
def worker(stop):
    while not stop.is_set():
        try:
            stamp=now();db=ROOT/"data"/"real_football.db";s=state(db,stamp);track(ROOT,db,stamp,s)
        except Exception as exc:print("V3 cycle held:",str(exc),flush=True)
        stop.wait(180)
def serve(port):
    # Reuse the existing dashboard launcher and all existing routes/workers.
    # V2's render callback is replaced in this process only.
    v.page=page
    stop=threading.Event();t=threading.Thread(target=worker,args=(stop,),daemon=True);t.start()
    try:v.serve(port)
    finally:stop.set();t.join(timeout=5)
def selftest():
    v.selftest()
    f=dict(legacy=.8,raw=.75,low=(.1,.12,.08))
    x=combine(f,(0,1),None)
    assert abs(x["consensus"]+x["one"]+x["zero"]-1)<1e-10
    assert x["agreement"]==.75 and abs(x["one"]-.15)<1e-10
    assert combine(f,None,None)["consensus"] is None
    assert wilson(10,10)<.8 and wilson(0,0) is None
    from types import SimpleNamespace
    m=SimpleNamespace(canonical_history_team=lambda l,t:t,resolve_team=lambda t:t)
    r=dict(id="x",competition="L",home="A",away="B",kickoff="2026-12-20T14:00:00+00:00",captured="2026-12-20T10:00:00+00:00")
    stamp=datetime.fromisoformat("2026-12-20T18:00:00+00:00");k=event_key(m,r)
    a={k:[(2,1,"hash",stamp,"https://example.test")]}
    assert candidate(r,m,a,{},stamp)[0][:2]==(2,1)
    assert candidate(r,m,a,{k:{(0,0)}},stamp)[0] is None
    assert candidate(r,m,{k:a[k]*2},{},stamp)[0] is None
    assert candidate(r,m,a,{},datetime.fromisoformat("2026-12-20T15:00:00+00:00"))[0] is None
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as td:
        root=Path(td);assert not paper_rows(root) and not path(root).exists()
        with closing(journal(root,True)) as c,c:
            assert c.execute("INSERT OR IGNORE INTO paper VALUES (?,?)",("x",safe_json(r))).rowcount==1
            assert c.execute("INSERT OR IGNORE INTO paper VALUES (?,?)",("x","{}")).rowcount==0
        assert paper_rows(root)==[r] and not v.journal_path(root).exists()
    print("PASS: V3 probability coherence, Wilson bound, source identity/conflict/time gates, immutable isolated paper store.")
def main():
    p=argparse.ArgumentParser();g=p.add_mutually_exclusive_group(required=True)
    for n in ("serve","backtest","cycle","self-test"):g.add_argument("--"+n,action="store_true")
    p.add_argument("--port",type=int,default=8770);a=p.parse_args();db=ROOT/"data"/"real_football.db"
    if a.self_test:selftest()
    elif a.backtest:report(ROOT,db)
    elif a.cycle:
        stamp=now();track(ROOT,db,stamp,state(db,stamp,True))
    elif a.serve:serve(a.port)
if __name__=="__main__":main()
