"""Football Research V21 | prospective multi-market paper journal.

Record first pre-kickoff model estimates, separately from priced previews.
Grade only from existing digest-verified completed-score archives; exact HT/FT
identity required for 2H. No extra Dino requests, no stakes, booking or
adjustments to production models. Separate Neon-persisted SQLite journal.
"""
from __future__ import annotations
import argparse
import ast
from collections import Counter,defaultdict
from contextlib import closing
from datetime import datetime,timedelta,timezone
from decimal import InvalidOperation
from hashlib import sha256
from html import escape
import json,math,os,sqlite3,subprocess,sys
from pathlib import Path
from unittest.mock import patch
import csv,io,zipfile
from pathlib import PurePosixPath

import football_cloud_second_half_v20_1 as v201
v20=v201.v20
v16=v20.v16
v15=v20.v15
v18=v20.v18
v19=v20.v19
ROOT=Path(__file__).resolve().parent
DATA=ROOT/"data"
DB=DATA/"real_football.db"
REL="league_research/multimarket_paper_v21.db"
JOURNAL=DATA/REL
UTC=timezone.utc
CODES=tuple(v16.LABELS)
PREFIX="MULTIMARKET_V21:"
RECORD="record-mixed"
GRADE="grade-mixed"
SUFFIX="\n\n# Football Research V21 multi-market paper operations\nfrom football_cloud_multimarket_v21 import configure_frontend as _fr_multimarket_v21\n_fr_multimarket_v21()\n"
SCHEMA="""
CREATE TABLE IF NOT EXISTS observations(
 id TEXT NOT NULL, market TEXT NOT NULL, league TEXT NOT NULL,
 home TEXT NOT NULL, away TEXT NOT NULL, canonical_home TEXT NOT NULL,
 canonical_away TEXT NOT NULL, kickoff TEXT NOT NULL, snapshot TEXT NOT NULL,
 recorded TEXT NOT NULL, pairing TEXT NOT NULL, probability REAL NOT NULL,
 model TEXT NOT NULL, odds TEXT, market_probability REAL, source_sha TEXT NOT NULL,
 PRIMARY KEY(id,market), UNIQUE(pairing,market),
 CHECK(probability>0 AND probability<1), CHECK(odds IS NULL OR market_probability IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS grades(
 id TEXT NOT NULL, market TEXT NOT NULL, result INTEGER NOT NULL CHECK(result IN (0,1)),
 hg INTEGER NOT NULL, ag INTEGER NOT NULL, hthg INTEGER, htag INTEGER,
 archive_sha TEXT NOT NULL, archive_captured TEXT NOT NULL, graded TEXT NOT NULL,
 PRIMARY KEY(id,market), FOREIGN KEY(id,market) REFERENCES observations(id,market)
);
"""

def now():return datetime.now(UTC)
def connect(path,write=False):
    if write:path.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(path if write else path.resolve().as_uri()+"?mode=ro",uri=not write,timeout=10)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    if write:
        c.executescript(SCHEMA)
    else:c.execute("PRAGMA query_only=ON")
    return c

def age():
    return timedelta(minutes=min(30,max(1,int(os.getenv("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30")))))

def stable(x):return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)
def rows_of(c):
    return c.execute("SELECT event_id,competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE status='not start'")

def forecasts(db,stamp,history=None,half=None):
    # Only the existing 19 exact mapped leagues whose result archive can
    # resolve final scores. Candidate leagues need their own score source.
    model,general,original,_=history or v16.load_histories(db,stamp)
    if half is None:half,half_info=v20.load_history(db,stamp)
    else:half_info={"state":"test"}
    held=Counter();valid=[];found=Counter();proposed=[]
    today=stamp.astimezone(v16.WAT).date()
    with closing(v16.open_db(db)) as c:
        c.execute("BEGIN")
        for row in rows_of(c):
            try:
                ko=v16.ts(row[4])
                if not stamp<ko or not today<=ko.astimezone(v16.WAT).date()<=today+timedelta(days=1):continue
                f,reason=v16.identity(row,stamp,age(),model)
                if not f:held[reason]+=1;continue
                if f["league"] not in v20.BASE_LEAGUES:held["No verified grading league mapping"]+=1;continue
                valid.append(f);found[f["key"]]+=1
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
                held["Malformed fixture evidence"]+=1
        for f in valid:
            if found[f["key"]]!=1:held["Ambiguous canonical fixture"]+=1;continue
            league=f["league"];H=f["H"];A=f["A"]
            try:
                probs,evidence=v16.model_values(general,original,league,stamp.date(),H,A)
                signal=half[league].signals(stamp.date(),H,A) if league in half else None
                if signal:
                    b,r,_=signal
                    probs["2h"]=(1-v15.blend(r[0],b[0],v20.WEIGHT)[0],"V15 frozen 2H blend")
            except (ValueError,TypeError,KeyError,ArithmeticError):
                held["Invalid model evidence"]+=1;continue
            for code in CODES:
                if code not in probs:
                    held[v16.LABELS[code]+": insufficient model evidence"]+=1;continue
                p,name=probs[code]
                if not math.isfinite(p) or not 0<p<1:
                    held["Invalid probability"]+=1;continue
                try:price=v20.exact_prices(c,f) if code=="2h" else v16.market_prices(c,f,code)
                except (ValueError,TypeError,KeyError,AttributeError,OverflowError,InvalidOperation):price=None
                if price and (not math.isfinite(price[1]) or not 0<price[1]<1):price=None
                proposed.append((f,code,p,name,price))
    return proposed,held,half_info

def append(path,proposed,stamp,clock=now):
    n=0;held=Counter();by=Counter();unpriced=Counter()
    with closing(connect(path,True)) as c,c:
        c.execute("BEGIN IMMEDIATE")
        for f,code,p,name,price in proposed:
            at=clock()
            if at.date()!=stamp.date() or not at-age()<=f["captured"]<=at<f["kickoff"]:
                held["Expired before record commit"]+=1;continue
            pairing=stable([f["league"],f["kickoff"].astimezone(v16.WAT).date().isoformat(),*sorted((f["H"],f["A"]))])
            body=(f["id"],code,f["league"],f["home"],f["away"],f["H"],f["A"],f["kickoff"].isoformat(),
                  f["captured"].isoformat(),at.isoformat(),pairing,p,name,str(price[0]) if price else None,
                  price[1] if price else None,sha256(stable(f["raw"]).encode()).hexdigest())
            added=c.execute("INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",body).rowcount
            if added:
                n+=1;by[code]+=1
                if price is None:unpriced[code]+=1
            else:held["Already recorded or canonical identity overlap"]+=1
    return n,held,by,unpriced

def record(db=DB,path=JOURNAL,stamp=None,clock=now,history=None,half=None):
    stamp=stamp or clock()
    proposed,held,info=forecasts(db,stamp,history,half)
    n,rejected,by,unpriced=append(path,proposed,stamp,clock)
    held.update(rejected)
    return {"status":"ok","eligible":len(proposed),"recorded":n,"by_market":dict(by),
            "unpriced":dict(unpriced),"held":dict(held),"half_history":info.get("state"),"paper_only":True}

def result_flag(code,h,a,hh=None,ha=None):
    if code=="o05":return int(h+a>=1)
    if code=="o15":return int(h+a>=2)
    if code=="home":return int(h>a)
    if code=="away":return int(a>h)
    if code=="draw":return int(h==a)
    if code=="2h":
        if hh is None or ha is None or not (0<=hh<=h and 0<=ha<=a):return None
        return int(h+a-hh-ha>=1)
    raise ValueError("Unknown market")

def archive_index(root,stamp,model):
    """Existing source archive; revalidate digest and scores. Half-time fields
    must exactly match full-time rows, with prior-day UTC cutoff."""
    import paper_dashboard_v4_repaired as d
    import over15_consensus_v3 as g
    from src.history_csv import DIVISION_NAMES
    from src.team_aliases import resolve_fdcouk_team
    from src.fixture_identity import canonical_history_team
    index=defaultdict(list);half=defaultdict(list);audit=Counter()
    if not d.results_path(root).is_file():return {},{},{"No results archive":1}
    primary=d.results_primary_identity()
    with closing(d.results_open(root)) as c:
        c.execute("BEGIN")
        for season, in c.execute("SELECT DISTINCT season FROM captures WHERE error=''"):
            rec=c.execute("SELECT c.captured,c.sha,a.raw,a.season FROM captures c JOIN archives a ON c.sha=a.sha WHERE c.season=? AND c.error='' ORDER BY c.id DESC LIMIT 1",(season,)).fetchone()
            if not rec:continue
            captured,digest,blob,actual=rec;cap=v16.ts(captured)
            if actual!=season or cap>stamp or sha256(blob).hexdigest()!=digest:raise ValueError("Archive integrity")
            raw,missing=d.results_archive_rows(blob,season,cap)
            full=defaultdict(list)
            for day,country,l,h,a,hg,ag,src in raw:
                if primary.get(l)!=country or l not in v20.BASE_LEAGUES:continue
                k=(day,l,g.canon(model,l,h),g.canon(model,l,a))
                if k[2]==k[3]:continue
                index[k].append((hg,ag,digest,cap))
                full[k].append(v15.Game(*k,hg,ag))
            unique={k:v[0] for k,v in full.items() if len(v)==1}
            candidates={};conflicts=set()
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                for div in DIVISION_NAMES:
                    members=[x for x in z.infolist() if not x.is_dir() and PurePosixPath(x.filename).name.upper()==div+".CSV"]
                    if len(members)!=1 or members[0].file_size>v15.MAX_FILE:continue
                    v15.parse_half_csv(z.read(members[0]),div,unique,stamp.date(),resolve_fdcouk_team,canonical_history_team,candidates,conflicts,audit)
            for k,ht in candidates.items():
                if k not in conflicts:half[k].append((*ht,digest,cap))
    return index,half,dict(audit)

def grade(db=DB,path=JOURNAL,root=ROOT,stamp=None,indexes=None):
    import over15_consensus_v3 as g
    import over15_accuracy_monitor_v4 as monitor
    stamp=stamp or now()
    if not path.exists():
        with closing(connect(path,True)):pass
    with closing(connect(path)) as c:
        pending=[dict(x) for x in c.execute("SELECT o.* FROM observations o LEFT JOIN grades g ON g.id=o.id AND g.market=o.market WHERE g.id IS NULL")]
    if not pending:return {"status":"ok","new_grades":0,"held":{}}
    model,full,_=v15.load_fulltime(db,stamp)
    known=defaultdict(set)
    for match in full:known[match.key].add((match.hg,match.ag))
    results,halves,audit=indexes if indexes is not None else archive_index(root,stamp,model)
    fixtures=monitor.current_fixtures(db);n=0;by=Counter();held=Counter()
    with closing(connect(path,True)) as c,c:
        c.execute("BEGIN IMMEDIATE")
        for r in pending:
            ko=v16.ts(r["kickoff"])
            if not v16.ts(r["snapshot"])<=v16.ts(r["recorded"])<ko or stamp<ko+timedelta(hours=2):
                held["Not ready for grading"]+=1;continue
            if monitor.changed(model,{**r,"competition":r["league"]},fixtures):
                held["Provider fixture identity changed"]+=1;continue
            key=(ko.astimezone(v16.WAT).date(),r["league"],r["canonical_home"],r["canonical_away"])
            found=results.get(key,[])
            if len(found)!=1:held["Missing or ambiguous full-time archive match"]+=1;continue
            h,a,digest,cap=found[0]
            if cap<ko+timedelta(hours=2) or cap>stamp:
                held["Archive capture too early or future"]+=1;continue
            if known.get(key) and known[key]!={(h,a)}:
                held["Stored history score conflict"]+=1;continue
            hh=ha=None
            if r["market"]=="2h":
                ht=halves.get(key,[])
                if len(ht)!=1 or ht[0][2:]!=(digest,cap):
                    held["No exact half-time archive match"]+=1;continue
                hh,ha=ht[0][:2]
            y=result_flag(r["market"],h,a,hh,ha)
            if y is None:held["Invalid half-time score"]+=1;continue
            added=c.execute("INSERT OR IGNORE INTO grades VALUES (?,?,?,?,?,?,?,?,?,?)",
                (r["id"],r["market"],y,h,a,hh,ha,digest,cap.isoformat(),stamp.isoformat())).rowcount
            n+=added;by[r["market"]]+=added
    return {"status":"ok","new_grades":n,"by_market":dict(by),"held":dict(held),"paper_only":True}

def statistics(rows):
    total=len(rows);graded=[r for r in rows if r["result"] is not None]
    n=len(graded)
    if not n:return (total,n,"—","—","—","—")
    scores=[(r["probability"],r["result"]) for r in graded]
    m=v19.binary_metrics(scores)
    return (total,n,f'{m["observed"]:.1%}',f'{sum(p for p,y in scores)/n:.1%}',f'{m["brier"]:.4f}',f'{m["log_loss"]:.4f}')

def table(head,rows):
    return '<div style="overflow-x:auto"><table><thead><tr>'+''.join('<th>'+escape(str(x))+'</th>' for x in head)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+escape(str(x))+'</td>' for x in r)+'</tr>' for r in rows)+'</tbody></table></div>'

def performance(path=JOURNAL):
    out='<section class="card"><h2>V21 · Multi-market prospective performance</h2><p>First pre-kickoff paper estimates only. Unpriced forecasts are model research, never part of a priced scenario. No historical backfill or promotion.</p>'
    if not path.exists():return out+'<p>No V21 journal yet. Run Record multi-market forecasts.</p></section>'
    with closing(connect(path)) as c:
        rows=[dict(r) for r in c.execute("SELECT o.*,g.result,g.hg,g.ag,g.hthg,g.htag,g.archive_captured FROM observations o LEFT JOIN grades g ON g.id=o.id AND g.market=o.market")]
    if not rows:return out+'<p>No eligible pre-kickoff observations yet.</p></section>'
    headers=["Market","Cohort","Recorded","Graded","Hit rate","Mean P","Brier","Log loss"]
    items=[]
    for code in CODES:
        for tag in ("priced","unpriced"):
            xs=[r for r in rows if r["market"]==code and (r["odds"] is not None)==(tag=="priced")]
            items.append((v16.LABELS[code],tag,*statistics(xs)))
    out+=table(headers,items)
    out+='<p>Lower Brier and log loss are better. Hit rates are event frequencies, not profit or whole-ticket accuracy. Markets may overlap on the same fixtures. Small samples are uncertain.</p>'
    # Fixed confidence bands, no fitted recalibration from these results.
    cal=[]
    for code in CODES:
        for tag in ("priced","unpriced"):
            for lo,hi in ((0,.5),(.5,.7),(.7,.8),(.8,.85),(.85,.9),(.9,1.01)):
                xs=[r for r in rows if r["market"]==code and (r["odds"] is not None)==(tag=="priced") and lo<=r["probability"]<hi]
                if xs:cal.append((v16.LABELS[code],tag,f"{lo:.0%}–{min(hi,1):.0%}",*statistics(xs)))
    out+='<details><summary>Calibration by probability band</summary>'+table(["Market","Cohort","Band","Recorded","Graded","Hit rate","Mean P","Brier","Log loss"],cal)+'</details>'
    league_rows=[]
    groups=defaultdict(list)
    for r in rows:groups[r["league"],r["market"],r["odds"] is not None].append(r)
    for (l,code,priced),xs in sorted(groups.items()):
        league_rows.append((l,v16.LABELS[code],"priced" if priced else "unpriced",*statistics(xs)))
    out+='<details><summary>League-level performance</summary>'+table(["League","Market","Cohort","Recorded","Graded","Hit rate","Mean P","Brier","Log loss"],league_rows)+'</details>'
    failures=Counter()
    for r in rows:
        if r["result"]==0:
            score=f'{r["hg"]}-{r["ag"]}'
            if r["market"]=="2h":score=f'HT {r["hthg"]}-{r["htag"]}; FT '+score
            failures[(r["market"],"priced" if r["odds"] is not None else "unpriced",score)]+=1
    out+='<details><summary>Failed-outcome patterns</summary>'+table(["Market","Cohort","Observed score","Count"],[(v16.LABELS[k],tag,s,n) for (k,tag,s),n in failures.most_common(40)])+'</details>'
    recent=[]
    for r in sorted(rows,key=lambda r:r["recorded"],reverse=True)[:60]:
        score="Pending" if r["result"] is None else f'{r["hg"]}-{r["ag"]} · '+("Hit" if r["result"] else "Miss")
        recent.append((r["home"]+" vs "+r["away"],v16.ts(r["kickoff"]).astimezone(v16.WAT).strftime("%d %b %H:%M"),v16.LABELS[r["market"]],f'{r["probability"]:.1%}',r["odds"] or "Unpriced",score))
    return out+'<details><summary>Latest 60 observations</summary>'+table(["Fixture","Kickoff WAT","Market","Model P","Snapshot odds","Result"],recent)+'</details></section>'

def register_path():
    import football_cloud as fc
    fc.DB_FILES=fc.DB_FILES|{REL}

def child(job):
    if os.getenv("RENDER","").lower()!="true" or not (DATA/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only write")
    try:report=record() if job==RECORD else grade()
    except Exception as exc:report={"status":"failed","reason":type(exc).__name__}
    print(PREFIX+json.dumps(report,sort_keys=True),flush=True)
def run_child(job):
    try:
        p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--job-child",job],cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=90,encoding="utf-8",errors="replace")
        lines=[x[len(PREFIX):] for x in p.stdout.splitlines() if x.startswith(PREFIX)]
        if p.returncode or len(lines)!=1:raise RuntimeError("V21 job failed")
        return json.loads(lines[0])
    except Exception as exc:return {"status":"failed","reason":type(exc).__name__}

def configure_frontend():
    import football_cloud_controls_v12 as controls
    controls.JOBS[RECORD]=("Record multi-market forecasts","Freeze first pre-kickoff probabilities; unpriced research tracked separately.")
    controls.JOBS[GRADE]=("Grade multi-market forecasts","Use the existing verified score archive, including exact half-time scores for 2H.")
    register_path()

def serve():
    import football_cloud_jobs_v3 as jobs
    register_path()
    jobs.SCOPE[RECORD]=(jobs.MAIN,REL);jobs.SCOPE[GRADE]=(jobs.MAIN,jobs.RESULTS,REL)
    jobs.WRITES[RECORD]=REL;jobs.WRITES[GRADE]=REL
    original=jobs.run_child
    jobs.run_child=lambda job:run_child(job) if job in (RECORD,GRADE) else original(job)
    v201.configure_preview()
    previous=v16.render
    def render(settings,rows=None,report=None,error=None):
        html=previous(settings,rows,report,error)
        try:p=performance()
        except Exception as exc:
            print("V21 performance unavailable:",type(exc).__name__,flush=True)
            p='<section class="card"><h2>V21 performance</h2><p>Journal unavailable; existing previews retained.</p></section>'
        html=html.replace("</main>",p+"</main>",1)
        return html.replace('<h2>V21 · Multi-market prospective performance</h2>',
                            '<h2 id="multimarket-performance">V21 · Multi-market prospective performance</h2>',1).replace("</nav>",'<a href="#multimarket-performance">Market performance</a></nav>',1)
    render._v20_1=True # V20.1 serve must not install a second diagnostic wrapper.
    v16.render=render
    print("V21: immutable separate multi-market records and grades; unpriced forecasts never enter scenarios.",flush=True)
    v201.serve()

def patch_workflow(old):
    import football_cloud_jobs_v3 as jobs
    import football_cloud_record_v5 as v5
    import football_cloud_history_v9 as v9
    base=v18.workflow_patch(v9.patch_workflow(v5.workflow_v5(v5.workflow_v4(jobs.WORKFLOW))))
    new=base.replace('            run_job fixtures || failed=1\n            exit "$failed"', '            if run_job fixtures; then\n              run_job record-mixed || failed=1\n            else\n              failed=1\n            fi\n            exit "$failed"',1)
    new=new.replace("              run_job record-v3 || failed=1","              run_job record-mixed || failed=1\n              run_job record-v3 || failed=1",1)
    new=new.replace("            run_job grade-v4 || failed=1","            run_job grade-v4 || failed=1\n            run_job grade-mixed || failed=1",1)
    new=new.replace("timeout-minutes: 29","timeout-minutes: 35",1)
    assert new.count("run_job record-mixed")==2 and new.count("run_job grade-mixed")==1
    if old==new:return old
    if old!=base:raise ValueError("Existing workflow differs from V18; send YAML. No files changed.")
    return new

def install(root=ROOT):
    a=root/"app.py";f=root/".github"/"workflows"/"football-auto-refresh.yml"
    app=a.read_text(encoding="utf-8");flow=f.read_text(encoding="utf-8")
    if SUFFIX in app:
        if not app.endswith(SUFFIX) or app.count(SUFFIX)!=1:raise ValueError("Unexpected V21 wrapper placement")
        app_new=app
    else:
        if "_fr_refresh_v18()" not in app or "_fr_multimarket_v21" in app:raise ValueError("Expected V18 wrapper")
        app_new=app+SUFFIX
    ast.parse(app_new);flow_new=patch_workflow(flow)
    plans=[(a,app,app_new,root/"data"/"app.pre-v21.py"),(f,flow,flow_new,root/"data"/"football-auto-refresh.pre-v21.yml")]
    for p,before,after,backup in plans:
        if before!=after and backup.exists() and backup.read_text(encoding="utf-8")!=before:raise ValueError("Existing backup conflict")
    for p,before,after,backup in plans:
        if before!=after:
            backup.parent.mkdir(exist_ok=True,parents=True);backup.write_text(before,encoding="utf-8")
            tmp=p.with_name(p.name+".v21.tmp");tmp.write_text(after,encoding="utf-8");tmp.replace(p)
            print("Updated:",p.relative_to(root))
    print("V21 install complete. Existing secret, URL, cadence, and V3/V4 jobs retained.")

def selftest():
    from tempfile import TemporaryDirectory
    from src.db import SCHEMA as MASTER_SCHEMA,_migrate
    from src import model
    import football_cloud_jobs_v3 as jobs
    import football_cloud_record_v5 as v5
    import football_cloud_history_v9 as v9
    import paper_dashboard_v4_repaired as dash
    t=datetime(2026,12,26,12,tzinfo=UTC)
    key="epl";league="Premier League";ko=t+timedelta(hours=3)
    def total(line):
        return {"key":"total","period":"game","line":line,"paused":False,"updated_at":t.isoformat(),
          "outcomes":[{"side":"over","point":line,"price":"1.25"},{"side":"under","point":line,"price":"3.90"}]}
    event={"id":"a"*32,"sport":"soccer","kind":"game","league":key,"status":"scheduled","live":False,
           "start_time":ko.isoformat(),"home":{"id":"h","name":"Test Club A"},"away":{"id":"a","name":"Test Club B"},
           "books":[{"key":v20.dino.BOOK,"markets":[total("0.5"),total("1.5")]}]}
    class Hist:
        def signals(self,*a):return (((.08,.18,.74),(.5,.25,.25)),((.07,.17,.76),(.55,.2,.25)),{})
    class OldHist:
        def features(self,*a):return {"legacy":.83}
    with TemporaryDirectory() as tmp:
        root=Path(tmp);db=root/"master.db";path=root/REL
        with closing(sqlite3.connect(db)) as c,c:c.executescript(MASTER_SCHEMA);_migrate(c)
        fixture=v20.v14.adapt(event,key,t,t)
        v20.dino.persist(db,[fixture])
        state=(model,{league:Hist()},{league:OldHist()},0)
        first=record(db,path,t,lambda:t,state,{league:Hist()})
        assert first["recorded"]==6 and first["unpriced"]=={"home":1,"away":1,"draw":1,"2h":1},first
        second=record(db,path,t,lambda:t,state,{league:Hist()})
        assert second["recorded"]==0
        with closing(connect(path)) as c:
            before=[dict(r) for r in c.execute("SELECT * FROM observations")]
        assert next(r for r in before if r["market"]=="2h")["odds"] is None
        assert next(r for r in before if r["market"]=="o15")["odds"]=="1.25"
        # A source-reported FT 2-0 with HT 1-0: second half has one goal.
        stamped=t+timedelta(days=1)
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as z:
            z.writestr("E0.csv","Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HTHG,HTAG,HTR\nE0,26/12/2026,Test Club A,Test Club B,2,0,H,1,0,H\n")
        archive=buf.getvalue()
        assert dash.results_refresh(root,fetch=lambda season:archive,clock=lambda:stamped).startswith("Source score archive refreshed")
        ind,ht,audit=archive_index(root,stamped,model)
        assert len(ind)==1 and len(ht)==1,(ind,ht,audit)
        with patch.object(v15,"load_fulltime",return_value=(model,[],{})):
            missing=grade(db,path,root,stamped,(ind,{},{}))
            assert missing["new_grades"]==5 and missing["held"]["No exact half-time archive match"]==1,missing
            final=grade(db,path,root,stamped)
            assert final["new_grades"]==1 and final["by_market"]=={"2h":1},final
            assert grade(db,path,root,stamped)["new_grades"]==0
        with closing(connect(path)) as c:
            after=[dict(r) for r in c.execute("SELECT * FROM observations")]
            outcomes=dict(c.execute("SELECT market,result FROM grades"))
        assert before==after and outcomes=={"o05":1,"o15":1,"home":1,"away":0,"draw":0,"2h":1},outcomes
        text=performance(path)
        assert "unpriced" in text and "Calibration by probability band" in text and "100.0%" in text
        assert result_flag("2h",2,0,2,0)==0
        assert result_flag("2h",2,0,3,0) is None
        # Actual expected V18 workflow chain, idempotent patch and validation.
        base=v18.workflow_patch(v9.patch_workflow(v5.workflow_v5(v5.workflow_v4(jobs.WORKFLOW))))
        f=root/".github"/"workflows"/"football-auto-refresh.yml";f.parent.mkdir(parents=True);f.write_text(base)
        a=root/"app.py";a.write_text("def _fr_refresh_v18():pass\n_fr_refresh_v18()\n")
        install(root);install(root)
        assert f.read_text().count("run_job record-mixed")==2
        assert f.read_text().count("run_job grade-mixed")==1
        assert a.read_text().endswith(SUFFIX)
        try:patch_workflow("unexpected")
        except ValueError:pass
        else:raise AssertionError("Unexpected workflow changed")
    register_path()
    import football_cloud as fc
    assert fc.eligible(REL)
    configure_frontend()
    import football_cloud_controls_v12 as controls
    assert RECORD in controls.JOBS and GRADE in controls.JOBS
    print("PASS: actual fixture identity, separate priced/unpriced observations, immutable first records, verified FT/HT archive join, missing HT holds, idempotent grading, performance display, workflow and storage path integration.")
    print("Synthetic fixtures/archive only. Live Neon, GitHub and Render not tested.")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    m.add_argument("--self-test",action="store_true")
    m.add_argument("--install",action="store_true")
    m.add_argument("--serve",action="store_true")
    m.add_argument("--job-child",choices=(RECORD,GRADE))
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.install:install()
    elif a.serve:serve()
    else:child(a.job_child)

if __name__=="__main__":main()
