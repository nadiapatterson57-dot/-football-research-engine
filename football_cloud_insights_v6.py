"""Read-only daily Over 1.5 analytics for the existing Render/Vercel engine.

Requires football_cloud_record_v5.py. Uses existing authenticated route:
    /over15-intelligence?view=report&days=14
No upstream API calls, database changes, new jobs or model changes.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
import math
import os
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlsplit

ROOT=Path(__file__).resolve().parent
DB=ROOT/"data"/"real_football.db"
UTC=timezone.utc
WAT=timezone(timedelta(hours=1))
MODELS=(("legacy","Hybrid V2"),("consensus","Consensus V3"),("v4","Low-score V4"),("market","Market de-vig"))
MIN_LEAGUE=30
FLOOR=.80

def ts(x):
    d=datetime.fromisoformat(x.replace("Z","+00:00"))
    if d.tzinfo is None:raise ValueError("Missing timezone")
    return d

def pct(x):return "—" if x is None else f"{100*x:.1f}%"
def num(x):return "—" if x is None else f"{x:.4f}"
def prob(x):return type(x) in (float,int) and math.isfinite(x) and 0<=x<=1

def summary(rows,key):
    pairs=[(float(r[key]),int(h+a>=2)) for r,h,a in rows if prob(r.get(key))]
    n=len(pairs)
    if not n:return dict(n=0,hits=0,actual=None,mean=None,brier=None,loss=None,upper_n=0,upper_hits=0,upper_rate=None,upper_lower=None)
    hits=sum(y for p,y in pairs)
    strong=[(p,y) for p,y in pairs if p>=FLOOR]
    sn=len(strong);sh=sum(y for p,y in strong)
    import over15_consensus_v3 as g
    return dict(n=n,hits=hits,actual=hits/n,mean=sum(p for p,y in pairs)/n,
        brier=sum((p-y)**2 for p,y in pairs)/n,
        loss=-sum(y*math.log(max(1e-15,p))+(1-y)*math.log(max(1e-15,1-p)) for p,y in pairs)/n,
        upper_n=sn,upper_hits=sh,upper_rate=sh/sn if sn else None,upper_lower=g.wilson(sh,sn))

def classify(rows,grades,model,archive,known,fixtures,stamp,archive_ok=True):
    """Revalidate immutable grades with existing source-matching and identity gates."""
    import over15_consensus_v3 as g
    import over15_accuracy_monitor_v4 as monitor
    results=[];invalid=0
    valid=[]
    for r in rows:
        try:
            k=g.event_key(model,r);ko=ts(r["kickoff"]);cap=ts(r["captured"])
            if cap>=ko or cap>stamp or not r.get("id") or k[2]==k[3]:raise ValueError("Invalid observation")
            valid.append((r,k,ko))
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):invalid+=1
    counts=Counter(k for r,k,ko in valid)
    for r,k,ko in valid:
        grade=grades.get(str(r["id"]))
        try:
            if counts[k]!=1 or monitor.changed(model,r,fixtures):
                status="Evidence held"
            elif grade is None:
                status="Upcoming" if ko>stamp else "Awaiting grade"
                # There may already be contradictory result evidence even without a grade.
                if ko+timedelta(hours=2)<=stamp and archive_ok:
                    _,why=g.candidate(r,model,archive,known,stamp)
                    if why in ("Stored history conflict","Identity conflict","Missing/ambiguous archive match") and archive.get(k):
                        status="Evidence held"
            elif not archive_ok:
                status="Evidence held"
            else:
                fresh,_=g.candidate(r,model,archive,known,stamp)
                if fresh is not None and tuple(fresh[:2])==tuple(grade[:2]):
                    results.append((r,"Graded",int(grade[0]),int(grade[1])))
                    continue
                status="Evidence held"
            results.append((r,status,None,None))
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            results.append((r,"Evidence held",None,None))
    return results,invalid

def fresh_fixtures(db,stamp):
    age=int(os.environ.get("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30"))
    if not 1<=age<=1440:raise ValueError("Invalid freshness setting")
    from src.fixture_identity import fixture_history_competition
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
        rows=c.execute("""SELECT kickoff_utc,updated_at,raw_json FROM fixtures
                         WHERE event_id LIKE 'dino:%' AND status='not start'
                         AND julianday(kickoff_utc)>julianday(?)""",(stamp.isoformat(),)).fetchall()
    fresh=0;leagues=set();latest=None
    for k,u,raw in rows:
        try:upd=ts(u)
        except (TypeError,ValueError,AttributeError):continue
        if upd>stamp:continue
        latest=upd if latest is None or upd>latest else latest
        if upd>=stamp-timedelta(minutes=age):
            fresh+=1
            comp=fixture_history_competition(raw)
            if comp:leagues.add(comp)
    return dict(total=len(rows),fresh=fresh,stale=len(rows)-fresh,leagues=len(leagues),latest=latest,age=age)

def read_report(stamp):
    import over15_consensus_v3 as g
    import over15_accuracy_monitor_v4 as m
    # Load previous-match evidence only; do not fit or update the model on a report page.
    model,history,_=g.v.load(DB,stamp)
    known=m.known_rows(history);fixtures=m.current_fixtures(DB)
    try:
        archive,_=g.archive_index(ROOT,stamp,model)
        archive_ok=True
    except Exception:
        archive={};archive_ok=False
    obs3=g.paper_rows(ROOT)
    grades3={eid:r for (co,eid),r in g.all_grades(ROOT).items() if co=="V3"}
    obs4,grades4=m.snapshot()
    v3,invalid3=classify(obs3,grades3,model,archive,known,fixtures,stamp,archive_ok)
    v4,invalid4=classify(obs4,grades4,model,archive,known,fixtures,stamp,archive_ok)
    return v3,v4,invalid3+invalid4,archive_ok,fresh_fixtures(DB,stamp)

def day_of(r):return ts(r["kickoff"]).astimezone(WAT).date()
def valid_scores(rows):
    return [(r,h,a) for r,status,h,a in rows if status=="Graded"]

def window(rows,stamp,days):
    today=stamp.astimezone(WAT).date()
    start=today-timedelta(days=days-1)
    return [x for x in rows if start<=day_of(x[0])<=today]

def common(rows):
    return [(r,h,a) for r,h,a in valid_scores(rows) if all(prob(r.get(key)) for key,_ in MODELS)]

def league_rows(rows):
    groups=defaultdict(list)
    for r,h,a in rows:groups[r["competition"]].append((r,h,a))
    ranked=[]
    for name,rs in groups.items():
        v3=summary(rs,"consensus");v4=summary(rs,"v4")
        ranked.append((name,v3,v4))
    # Only rank leagues with the preregistered descriptive sample minimum.
    return sorted(ranked,key=lambda x:(x[2]["n"]<MIN_LEAGUE,x[2]["brier"] if x[2]["n"]>=MIN_LEAGUE else 1,x[0]))

def table(headers,rows):
    out='<div class="scroll"><table><thead><tr>'+''.join('<th>'+escape(str(h))+'</th>' for h in headers)+'</tr></thead><tbody>'
    if not rows:out+='<tr><td colspan="'+str(len(headers))+'" class="muted">No eligible records yet.</td></tr>'
    for row in rows:out+='<tr>'+''.join('<td>'+escape(str(x))+'</td>' for x in row)+'</tr>'
    return out+'</tbody></table></div>'

CSS="""
:root{color-scheme:light;font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#f2f5f8;color:#172c3d}
*{box-sizing:border-box}body{margin:0}main{max-width:1220px;margin:auto;padding:24px}
header{display:flex;justify-content:space-between;gap:14px;align-items:flex-start;flex-wrap:wrap}
h1{font-size:28px;margin:5px 0}h2{font-size:19px;margin:0 0 14px}h3{font-size:15px;margin:20px 0 10px}
p{font-size:14px;line-height:1.6;margin:8px 0}a{color:#006b65;font-weight:600;text-decoration:none}
a:hover{text-decoration:underline}.muted{color:#617385}.nav{display:flex;gap:14px;flex-wrap:wrap;font-size:14px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:16px 0}
.card,section{background:#fff;border:1px solid #dbe3e9;border-radius:12px;padding:18px}
.card label{display:block;font-size:13px;color:#607584;margin-bottom:8px}.card strong{font-size:27px;display:block}
section{margin:14px 0}.scroll{overflow:auto}table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:11px 12px;text-align:left;border-bottom:1px solid #e7edf1;white-space:nowrap}
th{background:#f1f5f7;color:#425c6d;font-size:12px}tr:last-child td{border-bottom:0}
.range{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}.range a{border:1px solid #cbd9df;border-radius:8px;padding:8px 14px}
.range a.active{background:#006b65;color:white;border-color:#006b65}.notice{background:#fff5dc;border-radius:8px;padding:11px;color:#735319}
@media(max-width:600px){main{padding:12px}section{padding:13px}h1{font-size:23px}.cards{grid-template-columns:repeat(2,minmax(0,1fr))}.card{padding:13px}.card strong{font-size:23px}}
"""

def render(stamp,days,r3,r4,invalid,archive_ok,fresh):
    if days not in (7,14,30):raise ValueError("Invalid date range")
    today=stamp.astimezone(WAT).date()
    g3=window(r3,stamp,days);g4=window(r4,stamp,days)
    s3=Counter(x[1] for x in g3);s4=Counter(x[1] for x in g4)
    common_rows=common(g4)
    cmp=[(label,summary(common_rows,key)) for key,label in MODELS]
    latest=fresh["latest"].astimezone(WAT).strftime("%d %b %Y, %H:%M:%S") if fresh["latest"] else "Not yet"
    cards=[("V3 recorded",len(g3)),("V3 graded",s3["Graded"]),("V4 recorded",len(g4)),("Common comparison sample",len(common_rows)),
           ("Fresh Dino fixtures",fresh["fresh"]),("Stale future Dino fixtures",fresh["stale"])]
    out='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Daily accuracy | Football Research</title><style>'+CSS+'</style></head><body><main>'
    out+='<header><div><h1>Over 1.5 · Performance report</h1><p class="muted">Prospective paper forecasts · '+escape(stamp.astimezone(WAT).strftime("%d %B %Y, %H:%M WAT"))+'</p></div><nav class="nav"><a href="/">Control centre</a><a href="/over15-intelligence">Over 1.5 Intelligence</a><a href="/match-results">Match results</a></nav></header>'
    out+='<div class="range">'+''.join('<a class="'+('active' if n==days else '')+'" href="/over15-intelligence?view=report&amp;days='+str(n)+'">'+str(n)+' days</a>' for n in (7,14,30))+'</div>'
    out+='<div class="cards">'+''.join('<div class="card"><label>'+escape(k)+'</label><strong>'+escape(str(v))+'</strong></div>' for k,v in cards)+'</div>'
    out+='<p class="muted">Latest future Dino fixture snapshot: '+escape(latest)+' WAT · '+str(fresh["leagues"])+' leagues with fresh records · freshness limit '+str(fresh["age"])+' minutes. A fresh snapshot is not a guarantee that the bookmaker price remains unchanged. This report makes no upstream API requests.</p>'
    if invalid or not archive_ok:out+='<p class="notice">'+('Some source evidence could not be revalidated. Affected grades are held. ' if not archive_ok else '')+str(invalid)+' malformed observations excluded.</p>'
    daily=[]
    for i in range(days):
        d=today-timedelta(days=i)
        a=[x for x in g3 if day_of(x[0])==d];b=[x for x in g4 if day_of(x[0])==d]
        if not a and not b:continue
        for name,items,key in (("V3",a,"consensus"),("V4",b,"v4")):
            c=Counter(x[1] for x in items);m=summary(valid_scores(items),key)
            if not items:continue
            daily.append((d.strftime("%d %b %Y"),name,len(items),c["Graded"],c["Upcoming"],c["Awaiting grade"],c["Evidence held"],
                          m["hits"],pct(m["actual"]),pct(m["mean"]),num(m["brier"])))
    out+='<section><h2>Daily record and result tracking</h2><p class="muted">Kickoff date in Nigeria. V3 and V4 may cover the same fixtures; their totals are not added together. Actual O1.5 is the fraction of graded observations with two or more goals, not the accuracy of an accumulator.</p>'
    out+=table(["Date WAT","Cohort","Recorded","Graded","Upcoming","Awaiting grade","Evidence held","O1.5 hits","Actual O1.5","Mean estimate","Brier"],daily)+'</section>'
    out+='<section><h2>Model comparison · common V4 cohort</h2><p class="muted">Same immutable V4-journal observations for every model. Lower Brier and log loss indicate better probability estimates. The 80% band is descriptive only; it has not been independently validated as a betting rule.</p>'
    out+=table(["Model","Graded","Actual O1.5","Mean estimate","Brier","Log loss","80%+ count","80%+ hits","80%+ rate","Nominal Wilson lower"],
        [(label,m["n"],pct(m["actual"]),pct(m["mean"]),num(m["brier"]),num(m["loss"]),m["upper_n"],m["upper_hits"],pct(m["upper_rate"]),pct(m["upper_lower"])) for label,m in cmp])+'</section>'
    ranked=[];rank=0
    for name,a,b in league_rows(common_rows):
        enough=b["n"]>=MIN_LEAGUE
        if enough:rank+=1
        ranked.append((str(rank) if enough else "—",name,b["n"],pct(b["actual"]),num(a["brier"]),num(b["brier"]),
                       b["upper_n"],pct(b["upper_rate"]), "Descriptive" if enough else "Small sample"))
    out+='<section><h2>League performance</h2><p class="muted">Ranked by V4 Brier only when at least '+str(MIN_LEAGUE)+' common graded matches exist within the selected window. A small sample is not ranked. Brier can differ with league scoring prevalence, and 30 matches is a display minimum, not proof of reliability.</p>'
    out+=table(["Rank","Competition","Graded","Actual O1.5","V3 Brier","V4 Brier","V4 80%+ count","V4 80%+ rate","Status"],ranked)+'</section>'
    # Every under-1.5 result is one of these three scorelines.
    failure=Counter((h,a) for r,h,a in common_rows if h+a<2)
    total=len(common_rows)
    out+='<section><h2>Low-score failure breakdown</h2><p class="muted">Common graded V4 cohort in this date window. Includes all observations, not only high-probability selections.</p>'
    out+=table(["Final score","Count","Share of graded"],[(f"{h}-{a}",failure[(h,a)],pct(failure[(h,a)]/total if total else None)) for h,a in ((0,0),(1,0),(0,1))])+'</section>'
    # Pending includes tomorrow even though performance date filter ends today.
    up=[(r,st) for r,st,h,a in r4 if st=="Upcoming"]
    up.sort(key=lambda x:x[0]["kickoff"])
    out+='<section><h2>Upcoming first-recorded forecasts</h2><p class="muted">Paper journal observations, not a current pick list. Prices may have changed; no booking is offered. Future fixtures are outside the performance totals until their kickoff date.</p>'
    out+=table(["Kickoff WAT","Competition","Fixture","V3","V4","Recorded WAT"],
               [(ts(r["kickoff"]).astimezone(WAT).strftime("%d %b %H:%M"),r["competition"],r["home"]+" vs "+r["away"],
                 pct(r.get("consensus") if prob(r.get("consensus")) else None),pct(r.get("v4") if prob(r.get("v4")) else None),
                 ts(r["captured"]).astimezone(WAT).strftime("%d %b %H:%M")) for r,st in up[:100]])+'</section>'
    out+='<section><h2>Recent source-matched scores</h2>'
    recent=sorted(common_rows,key=lambda x:x[0]["kickoff"],reverse=True)[:100]
    out+=table(["Kickoff WAT","Competition","Fixture","Full-time","O1.5 outcome","V3 estimate","V4 estimate"],
        [(ts(r["kickoff"]).astimezone(WAT).strftime("%d %b %H:%M"),r["competition"],r["home"]+" vs "+r["away"],f"{h}-{a}",
          "Over" if h+a>=2 else "Under",pct(r["consensus"]),pct(r["v4"])) for r,h,a in recent])+'</section>'
    return out+'</main></body></html>'

def page(days):
    stamp=datetime.now(UTC)
    return render(stamp,days,*read_report(stamp))

def serve():
    import football_cloud_free as free
    import football_cloud_record_v5 as recorder
    import over15_accuracy_monitor_v4 as monitor
    original_handler=free.handler
    original_page=monitor.page
    def linked_page(c,day):
        html=original_page(c,day)
        link='<p><a href="/over15-intelligence?view=report&amp;days=14">Daily accuracy and league performance</a></p>'
        return html.replace("</header>",link+"</header>",1)
    monitor.page=linked_page
    def handler():
        base=original_handler()
        class Local(base):
            def do_GET(self):
                p=urlsplit(self.path)
                if p.path!="/over15-intelligence" or "view=" not in p.query:
                    return super().do_GET()
                if not self.valid_host():
                    return self.send_body(403,"Forbidden host","text/plain")
                try:
                    q=parse_qs(p.query,max_num_fields=4,strict_parsing=True)
                    if set(q)-{"view","days"} or q.get("view")!=["report"] or q.get("days",["14"]) not in (["7"],["14"],["30"]):
                        raise ValueError("Invalid report query")
                    html=page(int(q.get("days",["14"])[0]))
                    return self.send_body(200,html)
                except Exception as exc:
                    print("Daily accuracy report unavailable:",type(exc).__name__,flush=True)
                    return self.send_body(409,"Daily report unavailable. Check Render logs.","text/plain")
        return Local
    free.handler=handler
    print("V6 daily accuracy report enabled; no additional background jobs or API use.",flush=True)
    recorder.serve()

def selftest():
    from types import SimpleNamespace
    import over15_consensus_v3 as g
    stamp=datetime(2026,12,26,17,tzinfo=UTC)
    model=SimpleNamespace(canonical_history_team=lambda l,t:t,resolve_team=lambda t:t)
    r={"id":"one","competition":"League <test>","home":"A <script>","away":"B",
       "kickoff":"2026-12-26T12:00:00+00:00","captured":"2026-12-26T10:00:00+00:00",
       "legacy":.8,"consensus":.85,"v4":.9,"market":.75}
    k=g.event_key(model,r)
    archive={k:[(2,1,"sha",stamp,"https://example.test")]}
    grade={"one":(2,1,"source","sha",stamp.isoformat(),stamp.isoformat())}
    rows,invalid=classify([r],grade,model,archive,{}, {},stamp)
    assert invalid==0 and rows[0][1]=="Graded"
    assert summary(common(rows),"v4")["n"]==1
    assert abs(summary(common(rows),"v4")["brier"]-.01)<1e-10
    assert classify([r],grade,model,archive,{k:{(0,0)}},{},stamp)[0][0][1]=="Evidence held"
    assert classify([r],grade,model,archive,{}, {},stamp,False)[0][0][1]=="Evidence held"
    assert classify([r,dict(r,id="two")],grade,model,archive,{}, {},stamp)[0][0][1]=="Evidence held"
    assert classify([r],{},model,archive,{}, {},stamp)[0][0][1]=="Awaiting grade"
    assert classify([dict(r,kickoff="2026-12-27T12:00:00+00:00")],{},model,archive,{}, {},stamp)[0][0][1]=="Upcoming"
    assert day_of(dict(r,kickoff="2026-12-25T23:30:00+00:00")).isoformat()=="2026-12-26"
    f=dict(total=20,fresh=2,stale=18,leagues=1,latest=stamp,age=30)
    html=render(stamp,14,rows,rows,0,True,f)
    assert "A &lt;script&gt;" in html and "A <script>" not in html
    assert "Small sample" in html and "0.0100" in html
    assert "No eligible records yet." in render(stamp,14,[],[],0,True,f)
    assert summary([],"v4")["brier"] is None
    print("PASS: evidence revalidation, conflict and duplicate holds, WAT day boundaries, matched-cohort metrics, small-sample gate, empty states, HTML escaping.")
    print("Live Render/Neon dashboard not tested here.")

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    m.add_argument("--serve",action="store_true")
    m.add_argument("--self-test",action="store_true")
    a=p.parse_args()
    if a.self_test:selftest()
    else:serve()
