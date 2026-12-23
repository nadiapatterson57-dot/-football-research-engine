"""Add-on for paper_dashboard_v4_repaired.py; read-only source DB.
Run --serve, --backtest, --record today/tomorrow or --self-test.
Paper journal is separate; no betting or production model mutation.
"""
import argparse
from collections import defaultdict, Counter, deque
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from math import exp, log
from pathlib import Path
import json, os, sqlite3, threading
from urllib.parse import parse_qs, urlsplit
from html import escape

ROOT = Path(__file__).resolve().parent
VERSION = "over15-challenger-1"
TRAIN_START = date(2025,7,1)
EVAL_START = date(2026,7,1)
MIN_TEAM = 15
MIN_VENUE = 5
MIN_LEAGUE = 100
MAX_AGE_DAYS = 120
BANDS = (.70,.75,.80,.85,.90)
NAMES = ("League", "Hybrid V2", "Challenger raw", "Challenger calibrated")
UTC = timezone.utc
WAT = timezone(timedelta(hours=1))

def clip(p, a=.001, b=.999): return max(a,min(b,p))
def logistic(x): return 1/(1+exp(-clip(x,-25,25)))
def logit(p): p=clip(p); return log(p/(1-p))
def mean(xs): return sum(xs)/len(xs)
def under(h,a,rho=-.08):
    # DC mass for 0-0, 1-0 and 0-1 exactly; normalised full distribution.
    z=exp(-h-a)
    return (z*(1-h*a*rho),z*h*(1+a*rho),z*a*(1+h*rho))

class History:
    def __init__(self, model):
        self.model=model
        self.base=model._HybridHistory()
        self.teams=defaultdict(lambda:deque(maxlen=20))
        self.home=defaultdict(lambda:deque(maxlen=15))
        self.away=defaultdict(lambda:deque(maxlen=15))
        self.h2h=defaultdict(lambda:deque(maxlen=5))
        self.league=deque(maxlen=300)
    def add(self,day,h,a,hg,ag):
        self.base.add(h,a,hg,ag)
        self.teams[h].append((day,hg,ag));self.teams[a].append((day,ag,hg))
        self.home[h].append((day,hg,ag));self.away[a].append((day,ag,hg))
        self.h2h[tuple(sorted((h,a)))].append((day,hg,ag))
        self.league.append((day,hg,ag))
    def features(self,day,h,a):
        def recent(rows,days=365):
            return [r for r in rows if 0 < (day-r[0]).days <= days]
        H,A=recent(self.teams.get(h,[])),recent(self.teams.get(a,[]))
        HV,AV=recent(self.home.get(h,[])),recent(self.away.get(a,[]))
        L=recent(self.league,550)
        if len(L)<MIN_LEAGUE or min(len(H),len(A))<MIN_TEAM or min(len(HV),len(AV))<MIN_VENUE:return None
        if max((day-H[-1][0]).days,(day-A[-1][0]).days)>MAX_AGE_DAYS:return None
        pair=self.base.predict(h,a,self.model)
        if pair is None:return None
        p,b=pair; legacy=self.model._frozen_blend(p,b)[0]
        league=(sum(x+y>=2 for _,x,y in L)+1)/(len(L)+2)
        mh=(sum(x for _,x,y in L)+14)/(len(L)+10)
        ma=(sum(y for _,x,y in L)+11)/(len(L)+10)
        def avg(rs,i,prior,k):return (sum(r[i] for r in rs)+k*prior)/(len(rs)+k)
        def form(rs,i,prior):
            return .5*avg(rs[-5:],i,prior,8)+.3*avg(rs[-10:],i,prior,8)+.2*avg(rs[-20:],i,prior,8)
        overall=(mh+ma)/2
        lh=clip(.55*avg(HV,1,mh,10)*avg(AV,2,mh,10)/mh
                +.45*form(H,1,overall)*form(A,2,overall)/overall*mh/overall,.15,4.5)
        la=clip(.55*avg(AV,1,ma,10)*avg(HV,2,ma,10)/ma
                +.45*form(A,1,overall)*form(H,2,overall)/overall*ma/overall,.15,4.5)
        low=under(lh,la); dc=1-sum(low)
        def rate(rs):
            return (sum(x+y>=2 for _,x,y in rs)+12*league)/(len(rs)+12)
        emp=mean([rate(H[-10:]),rate(A[-10:]),rate(H),rate(A),rate(HV),rate(AV)])
        hh=recent(self.h2h.get(tuple(sorted((h,a))),[]),730)
        hhp=rate(hh)
        raw=clip(.55*dc+.25*emp+.15*league+.05*hhp)
        return dict(league=league,legacy=legacy,raw=raw,dc=dc,low=low,lh=lh,la=la,
            evidence=(len(H),len(A),len(HV),len(AV)),h2h=len(hh),
            h_under=mean([x+y<=1 for _,x,y in H[-10:]]),
            a_under=mean([x+y<=1 for _,x,y in A[-10:]]),
            h_zero=mean([x==0 for _,x,y in H[-10:]]),a_zero=mean([x==0 for _,x,y in A[-10:]]),
            h_cs=mean([y==0 for _,x,y in H[-10:]]),a_cs=mean([y==0 for _,x,y in A[-10:]]))

def fit(rows):
    # Ridge-regularised logistic recalibration, prior intercept 0 and slope 1.
    # Small training data: no fitted transform; report explicit unavailable.
    if len(rows)<300 or min(sum(y for _,y in rows),sum(1-y for _,y in rows))<40:return None
    a,b=0.,1.
    # Stable gradient descent for two variables, fixed iterations; no holdout tuning.
    for _ in range(400):
        ga=10*a;gb=10*(b-1)
        for p,y in rows:
            x=logit(p);e=logistic(a+b*x)-y;ga+=e;gb+=e*x
        a=clip(a-.12*ga/len(rows),-3,3)
        b=clip(b-.12*gb/len(rows),0,3)
    return a,b

def calibrated(raw,coef):return logistic(coef[0]+coef[1]*logit(raw)) if coef is not None else None

def walk(rows,model):
    histories=defaultdict(lambda:History(model));train=[];tests=[];coef=None;fitted=False
    counts=Counter()
    for day,batch in groupby(rows,key=lambda r:r[0]):
        batch=list(batch)
        if day>=EVAL_START and not fitted:coef=fit(train);fitted=True
        if day>=TRAIN_START:
            for _,c,h,a,hg,ag in batch:
                phase="train" if day<EVAL_START else "eval";counts[phase+" total"]+=1
                f=histories[c].features(day,h,a)
                if f is None:continue
                y=int(hg+ag>=2);counts[phase+" eligible"]+=1
                if phase=="train": train.append((f["raw"],y))
                else: tests.append((day,c,h,a,hg,ag,f))
        for _,c,h,a,hg,ag in batch:histories[c].add(day,h,a,hg,ag)
    if not fitted:coef=fit(train)
    return histories,coef,tests,counts

def metrics(ps):
    if not ps:return None
    return len(ps),mean([y for p,y in ps]),mean([p for p,y in ps]),mean([(p-y)**2 for p,y in ps]),mean([-y*log(clip(p))-(1-y)*log(1-clip(p)) for p,y in ps])

def values(f,coef):return (f["league"],f["legacy"],f["raw"],calibrated(f["raw"],coef))

def summary(tests,coef):
    ys=[int(hg+ag>=2) for _,_,_,_,hg,ag,_ in tests]
    return [(n,metrics([(p,y) for r,y in zip(tests,ys) for p in [values(r[-1],coef)[i]] if p is not None])) for i,n in enumerate(NAMES)]

def load(db,now):
    from src import model
    if model.MODEL_VERSION!="hybrid_v2":raise ValueError("Unexpected production model version; review required")
    supported={x for m in model.COUNTRY_LEAGUES.values() for x in m.values()}
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
        c.execute("PRAGMA query_only=ON");c.execute("BEGIN")
        rows,audit=model._load_prior_rows(c,model.canonical_history_team,supported,now.date())
    return model,rows,audit

def build(db,now):
    m,rows,audit=load(db,now);hist,coef,tests,counts=walk(rows,m)
    return m,rows,audit,hist,coef,tests,counts

def forecasts(db,now,day,state):
    import paper_dashboard_v4_repaired as d
    m,rows,audit,hist,coef,tests,counts=state
    dep=d.dependencies()
    age=int(os.environ.get("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30"))
    if not 1<=age<=1440:raise ValueError("Invalid snapshot age")
    target=now.astimezone(WAT).date()+timedelta(days=day=="tomorrow")
    result=[];held=Counter()
    with closing(d.v3.ro(db)) as c:
        for eid,comp,h,a,k,raw,u,status in c.execute("SELECT event_id,competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE status='not start'"):
            try:
                start,upd=d.ts(k),d.ts(u)
                if start<=now or start.astimezone(WAT).date()!=target:continue
                if not now-timedelta(minutes=age)<=upd<=now:held["Stale fixture"]+=1;continue
                key=dep.identity(raw)
                if not key or key not in hist:held["Unsupported league"]+=1;continue
                event=json.loads(raw);n=dep.normalize.normalize(event)
                if not (n["event_id"]==eid and n["home"]==h and n["away"]==a and n["competition"]==comp and d.ts(n["kickoff"])==start and n["is_prematch"] and n["status"]=="not start"):
                    held["Fixture mismatch"]+=1;continue
                H,A=[m.canonical_history_team(key,m.resolve_team(t)) for t in (h,a)]
                if H==A:held["Team identity conflict"]+=1;continue
                f=hist[key].features(now.date(),H,A)
                if f is None:held["Insufficient or stale team history"]+=1;continue
                prices=d.market_prices(c,eid,"over15",now,age)
                if prices is None or prices!=d.raw_prices(event,"over15"):held["Incomplete or inactive exact O/U 1.5"]+=1;continue
                o,u=prices["Over 1.5"],prices["Under 1.5"]
                market=(1/o)/(1/o+1/u);cal=calibrated(f["raw"],coef)
                result.append(dict(id=eid,competition=key,home=h,away=a,kickoff=start.isoformat(),captured=now.isoformat(),version=VERSION,
                    over=o,under=u,market=market,cal=cal,coef=coef,**f))
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError):held["Invalid fixture or market"]+=1
    return sorted(result,key=lambda r:r["kickoff"]),held

def journal_path(root):return root/"data"/"league_research"/"over15_challenger_paper.db"
def journal(root,write=False):
    path=journal_path(root)
    if not write and not path.exists():return None
    if write:path.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(path if write else path.resolve().as_uri()+"?mode=ro",uri=not write)
    if write:
        c.execute("CREATE TABLE IF NOT EXISTS paper (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS grades (id TEXT PRIMARY KEY, hg INTEGER, ag INTEGER, url TEXT, recorded TEXT)")
    return c

def record(root,day):
    now=datetime.now(UTC);db=root/"data"/"real_football.db";state=build(db,now)
    rows,held=forecasts(db,now,day,state)
    with closing(journal(root,True)) as c,c:
        new=0
        for r in rows:
            if datetime.fromisoformat(r["kickoff"])<=datetime.now(UTC):continue
            new+=c.execute("INSERT OR IGNORE INTO paper VALUES (?,?)",(r["id"],json.dumps(r,allow_nan=False))).rowcount
    print("New immutable paper observations:",new,"| eligible:",len(rows),"| held:",dict(held))

def grade(root,eid,hg,ag,url):
    p=urlsplit(url)
    if p.scheme!="https" or not p.hostname or not (0<=hg<=30 and 0<=ag<=30):raise ValueError("Invalid score/source URL")
    with closing(journal(root,True)) as c,c:
        r=c.execute("SELECT body FROM paper WHERE id=?",(eid,)).fetchone()
        if not r:raise ValueError("Unknown paper observation")
        r=json.loads(r[0]);now=datetime.now(UTC)
        if now<datetime.fromisoformat(r["kickoff"])+timedelta(hours=2):raise ValueError("Too early for a final result")
        if c.execute("SELECT 1 FROM grades WHERE id=?",(eid,)).fetchone():raise ValueError("Grade already recorded")
        print(r["home"],"vs",r["away"],r["kickoff"],"|",hg,ag)
        if input("Confirm exact fixture and full-time result checked against source (YES): ")!="YES":return
        c.execute("INSERT INTO grades VALUES (?,?,?,?,?)",(eid,hg,ag,url,now.isoformat()))

def papers(root):
    c=journal(root)
    if c is None:return []
    with closing(c):
        return [(json.loads(r),h,a,u) for r,h,a,u in c.execute("SELECT p.body,g.hg,g.ag,g.url FROM paper p LEFT JOIN grades g ON p.id=g.id ORDER BY p.id")]

def fmt(p):return "N/A" if p is None else f"{p:.1%}"
def table(headers,rows):
    return "<div style='overflow:auto'><table><thead><tr>"+"".join("<th>"+escape(str(x))+"</th>" for x in headers)+"</tr></thead><tbody>"+"".join("<tr>"+"".join("<td>"+escape(str(x))+"</td>" for x in r)+"</tr>" for r in rows)+"</tbody></table></div>"
def metricrows(tests,coef):
    return [(n,*([s[0],fmt(s[1]),fmt(s[2]),f"{s[3]:.6f}",f"{s[4]:.6f}"] if s else ["N/A"]*5)) for n,s in summary(tests,coef)]

def page(c,day):
    import paper_dashboard_v4_repaired as d
    now=datetime.now(UTC);state=build(c.db,now)
    m,rows,audit,hist,coef,tests,counts=state
    forecasts_,held=forecasts(c.db,now,day,state);paper=papers(c.root)
    graded=[(r,h,a) for r,h,a,_ in paper if h is not None]
    html='<!doctype html><html><head><meta charset="utf-8"><title>Over 1.5 Intelligence</title><style>'+d.v3.CSS+'</style></head><body><aside></aside><main class="main"><header><h1>Over 1.5 Intelligence V2</h1></header>'
    html+='<section class="panel"><p>Independent paper challenger. No model promotion or staking. Only mapped real football leagues, prior-day history, fresh and complete active O/U 1.5 prices. No probability threshold is validated.</p>'
    html+=table(["Historical rows","Calibration sample","Evaluation sample","Fresh fixtures","Paper / attested grades"],[(len(rows),counts["train eligible"],counts["eval eligible"],len(forecasts_),f"{len(paper)} / {len(graded)}")])
    html+='<p><a href="/over15-intelligence?day=today">Today</a> · <a href="/over15-intelligence?day=tomorrow">Tomorrow</a> · <a href="/">Control centre</a></p></section>'
    html+='<section class="panel"><h2>Upcoming probability comparison — '+escape(day)+'</h2><p>Market removed margin proportionally. Model probability is unconditional; low-score components are raw DC estimates, not a calibrated scoreline split. Recent failures and clean sheets are last 10.</p>'
    html+=table(["Fixture / league","Kickoff WAT","Hybrid","Raw","Calibrated","Market","Model spread","O/U prices","Raw 0-0 / 1-0 / 0-1","Under last10 H/A","Failed to score H/A","Clean sheets H/A","History H/A venue H/A / H2H"],
        [(r["home"]+" vs "+r["away"]+" / "+r["competition"],datetime.fromisoformat(r["kickoff"]).astimezone(WAT).strftime("%d %b %H:%M"),fmt(r["legacy"]),fmt(r["raw"]),fmt(r["cal"]),fmt(r["market"]),fmt(max(x for x in (r["raw"],r["legacy"],r["cal"],r["market"]) if x is not None)-min(x for x in (r["raw"],r["legacy"],r["cal"],r["market"]) if x is not None)),f'{r["over"]:.2f} / {r["under"]:.2f}'," / ".join(map(fmt,r["low"])),fmt(r["h_under"])+" / "+fmt(r["a_under"]),fmt(r["h_zero"])+" / "+fmt(r["a_zero"]),fmt(r["h_cs"])+" / "+fmt(r["a_cs"]),str(r["evidence"])+" / "+str(r["h2h"])) for r in forecasts_])
    html+='<p>Held: '+escape(str(dict(held)))+'</p></section>'
    html+='<section class="panel"><h2>Chronological retrospective comparison</h2><p>Training: 2025/26; frozen evaluation: 2026/27 to prior UTC date. Same eligible matches for all available models. Previously examined dates are not a pristine holdout. Lower Brier and log loss are better. Calibration: '+escape(str(coef))+'</p>'
    head=["Model","N","Actual","Mean P","Brier","Log loss"]
    html+=table(head,metricrows(tests,coef))
    html+='<h3>Competition-level comparison</h3>'+table(["League"]+head,[(l,*r) for l in sorted({r[1] for r in tests}) for r in metricrows([x for x in tests if x[1]==l],coef)])
    bins=[]
    for i,name in enumerate(NAMES):
        for threshold in BANDS:
            selected=[r for r in tests if values(r[-1],coef)[i] is not None and values(r[-1],coef)[i]>=threshold]
            bad=Counter(f"{r[4]}-{r[5]}" for r in selected if r[4]+r[5]<2)
            bins.append((name,fmt(threshold),len(selected),fmt(1-sum(bad.values())/len(selected)) if selected else "N/A",bad["0-0"],bad["1-0"],bad["0-1"]))
    html+='<h3>Threshold diagnostics (research only)</h3>'+table(["Model","P cutoff","N","Observed rate","0-0","1-0","0-1"],bins)+'</section>'
    html+='<section class="panel"><h2>Prospective paper journal</h2><p>Record using --record today or --record tomorrow; grades are manually source-attested with --grade. No automatic backfill or original journal edits.</p>'
    perf=[]
    for k in ("legacy","raw","cal","market"):
        s=metrics([(r[k],int(h+a>=2)) for r,h,a in graded if r[k] is not None])
        perf.append((k,*([s[0],fmt(s[1]),fmt(s[2]),f"{s[3]:.6f}",f"{s[4]:.6f}"] if s else ["N/A"]*5)))
    html+=table(head,perf)+table(["ID","Fixture","Kickoff UTC","First recorded UTC","Hybrid","Raw","Calibrated","Market","Result"],[(r["id"],r["home"]+" vs "+r["away"],r["kickoff"],r["captured"],fmt(r["legacy"]),fmt(r["raw"]),fmt(r["cal"]),fmt(r["market"]),"Awaiting" if h is None else f"{h}-{a} (attested)") for r,h,a,_ in paper])+'</section></main></body></html>'
    return html

def serve(port):
    import paper_dashboard_v4_repaired as d
    from http.server import ThreadingHTTPServer
    c=d.v3.Centre(ROOT)
    c.startup_hashes=d.fingerprints(ROOT);d.dependencies()
    base=d.handler(c,port)
    old=d.professional_layout
    def layout(body,route,query,theme):
        html=old(body,route,query,theme)
        link='<a href="/over15-intelligence"'+(' class="active" aria-current="page"' if route=="/over15-intelligence" else '')+'>Over 1.5 Intelligence</a>'
        if route=="/over15-intelligence":html=html.replace(' class="active" aria-current="page"','').replace('<strong>Control centre</strong>','<strong>Over 1.5 Intelligence</strong>')
        return html.replace('</nav>',link+'</nav>',1)
    d.professional_layout=layout
    class Handler(base):
        def do_GET(self):
            if urlsplit(self.path).path!="/over15-intelligence":return super().do_GET()
            if not self.valid_host():return self.send_body(403,"Forbidden host","text/plain")
            try:
                q=parse_qs(urlsplit(self.path).query,max_num_fields=4);day=q.get("day",["today"])
                if len(day)!=1 or day[0] not in ("today","tomorrow"):raise ValueError("Choose today or tomorrow")
                return self.send_body(200,page(c,day[0]))
            except Exception as e:return self.send_body(409,"Over 1.5 unavailable: "+str(e),"text/plain; charset=utf-8")
    with ThreadingHTTPServer(("127.0.0.1",port),Handler) as server:
        stop=threading.Event();workers=[]
        for env,fn,args in (("ETHIOPIA_AUTO_REFRESH",d.eth_auto_worker,(c.root,c.db,stop)),("MATCH_RESULTS_AUTO_REFRESH",d.results_worker,(c.root,stop))):
            if os.environ.get(env,"1")!="0":
                t=threading.Thread(target=fn,args=args,daemon=True);t.start();workers.append(t)
        print(f"Dashboard: http://127.0.0.1:{port}/over15-intelligence",flush=True)
        try:server.serve_forever()
        except KeyboardInterrupt:pass
        finally:
            stop.set()
            for t in workers:t.join(timeout=5)
    c.wait()

def selftest():
    from src import model
    for h,a in ((.15,.15),(1.3,1.1),(4.5,4.5)):
        x=under(h,a);z=under(a,h)
        assert all(0<=v<=1 for v in x) and sum(x)<1 and abs(x[1]-z[2])<1e-12
    assert sum(under(.5,.5))>sum(under(2,2))
    a=fit([(0.8,1)]*240+[(0.8,0)]*160);assert a and calibrated(.8,a)<.8
    assert fit([(0.8,1)]*20) is None
    h=History(model);day=date(2026,12,1)
    for i in range(120,0,-1):
        h.add(day-timedelta(days=i),"A" if i%2 else "B","B" if i%2 else "A",2,1)
    f=h.features(day,"A","B");assert f and 0<f["raw"]<1
    assert h.features(day,"A","Missing") is None
    assert h.features(day+timedelta(days=400),"A","B") is None
    # Same-day scores must not affect that day's forecasts, and eval outcomes
    # must not alter the fitted coefficients.
    start=TRAIN_START-timedelta(days=160)
    rows=[]
    for i in range((EVAL_START-start).days+4):
        dt=start+timedelta(days=i)
        rows.append((dt,"T","A","B",2,1 if i%4 else 0) if i%2 else (dt,"T","B","A",0,0 if i%4 else 2))
    _,co,tests,counts=walk(rows,model)
    changed=[(*r[:4],0,0) if r[0]==EVAL_START else r for r in rows]
    _,co2,tests2,_=walk(changed,model)
    assert co is not None and co==co2 and tests and tests[0][-1]==tests2[0][-1]
    assert len(tests)==len(tests2)
    print("PASS: low-score math, symmetry, calibration, missing/stale history gates, chronological fit and same-day isolation.")

def main():
    ap=argparse.ArgumentParser();g=ap.add_mutually_exclusive_group(required=True)
    for x in ("serve","backtest","self-test"):g.add_argument("--"+x,action="store_true")
    g.add_argument("--record",choices=["today","tomorrow"])
    g.add_argument("--grade",nargs=4,metavar=("EVENT_ID","HG","AG","HTTPS_SOURCE"))
    ap.add_argument("--port",type=int,default=8770);a=ap.parse_args()
    if a.self_test:selftest()
    elif a.serve:serve(a.port)
    elif a.record:record(ROOT,a.record)
    elif a.grade:grade(ROOT,a.grade[0],int(a.grade[1]),int(a.grade[2]),a.grade[3])
    else:
        m,rows,audit,hist,coef,tests,counts=build(ROOT/"data"/"real_football.db",datetime.now(UTC))
        print("Historical rows:",len(rows),"| audit:",dict(audit),"| counts:",dict(counts),"| calibration:",coef)
        print("Model | N | Actual | Mean P | Brier | Log loss")
        for r in metricrows(tests,coef):print(" | ".join(map(str,r)))
        for league in sorted({r[1] for r in tests}):
            print("\n",league)
            for r in metricrows([x for x in tests if x[1]==league],coef):print(" | ".join(map(str,r)))
        print("Retrospective only. No automatic promotion or profitability claim.")
if __name__=="__main__":main()
