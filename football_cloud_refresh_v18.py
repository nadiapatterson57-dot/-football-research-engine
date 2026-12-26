"""V18: quota-paced, shared 30-minute full-time research refresh slots.

One durable attempt per slot before paid requests; preserves V14/V16 source
and model gates, V17 diagnostics and the existing six-hour history/grade jobs.
Install beside the existing project modules; see --install and --self-test.
"""
from __future__ import annotations
import argparse
import ast
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch
import football_cloud_credit_v7 as credit
import football_cloud_dino_v4 as dino
import football_cloud_market_v14 as v14
import football_cloud_coverage_v17 as v17

ROOT=Path(__file__).resolve().parent
DB=ROOT/"data"/"real_football.db"
UTC=timezone.utc
STEP=timedelta(minutes=30)
CAP=10
TABLE="dino_refresh_attempt_v18"
PREFIX="DINO_REFRESH_V18:"
SUFFIX="\n\n# Football Research V18 refresh controls\nfrom football_cloud_refresh_v18 import configure_frontend as _fr_refresh_v18\n_fr_refresh_v18()\n"

def slot_for(stamp):
    t=stamp.astimezone(UTC)-timedelta(minutes=17)
    return t.replace(minute=(t.minute//30)*30,second=0,microsecond=0)+timedelta(minutes=17)

def budget_for(stamp, remaining):
    if type(remaining) is not int or remaining<0:
        raise ValueError("Invalid remaining credits")
    t=stamp.astimezone(UTC)
    month=t.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    reset=(month+timedelta(days=32)).replace(day=1)
    slot=slot_for(t)
    # Hold during the first 17 minutes of a new UTC month; no old-month slot
    # consumes the newly reset monthly allowance.
    first=month+timedelta(minutes=17)
    count=max(1, int((reset-timedelta(microseconds=1)-max(first,slot))//STEP)+1)
    cap=0 if slot<first else min(CAP,max(0,(remaining-credit.RESERVE)//count))
    return cap,count,reset

def prioritized_order(db,stamp,finish,order):
    """Prioritize known stale/soon-expiring near fixtures, without trusting
    these records to establish fresh odds. Unknown leagues retain rotation."""
    need={}
    fresh_by_league={}
    by_comp={country+" - "+name:k for k,(country,name) in dino.LEAGUES.items()}
    try:
        with closing(v14.open_db(db)) as c:
            for eid,comp,kick,updated,raw in c.execute("SELECT event_id,competition,kickoff_utc,updated_at,raw_json FROM fixtures WHERE status='not start' AND event_id LIKE 'dino:%'"):
                try:
                    obj=json.loads(raw)
                    league=by_comp.get(comp)
                    ko=dino.parse_ts(kick); obs=dino.parse_ts(updated)
                    if league not in order or not stamp<=ko<finish or obs>stamp or obj.get("_source")!="dino.markets" or obj.get("_book")!=dino.BOOK or eid!="dino:"+str(obj.get("_source_event_id")):
                        continue
                    if stamp-obs>=timedelta(minutes=20):
                        need[league]=min(need.get(league,ko),ko)
                    else:
                        fresh_by_league[league]=True
                except (ValueError,TypeError,AttributeError,KeyError,OverflowError):
                    continue
    except sqlite3.Error:
        return order
    # Stale known first; discovered-but-unknown second; already fresh last.
    return sorted(order,key=lambda x:(0 if x in need else 1 if x not in fresh_by_league else 2,need.get(x,finish),order.index(x)))

# Proven V17 paging and V14 market verification, with V18 pacing.
def collect_pages(key, stamp):
    import requests
    start = time.monotonic()
    slot = slot_for(stamp)
    nxt = slot + STEP
    # Scope to source-displayed today + tomorrow in Nigeria.
    end = datetime.combine(stamp.astimezone(dino.WAT).date()+timedelta(days=2),
                           datetime.min.time(), dino.WAT).astimezone(UTC)
    near_end = min(stamp+timedelta(hours=3), end)
    seen = {}
    raw_ids = set()
    queried = set()
    s = requests.Session()
    s.headers.update({"Authorization":"Bearer "+key, "Accept":"application/json"})
    report = dict(status="ok", fixtures=0, odds=0, credits=0, held=0,
                  leagues_queried=0, pages_queried=0, near_fixtures=0,
                  later_fixtures=0, over15_complete=0, near_credits=0,
                  later_credits=0, v17=True, v18=True, phase_first_pass={}, phase_pages={}, slot=slot.isoformat(), next_refresh_utc=nxt.isoformat())
    try:
        catalog, left = dino.request(s, "/leagues", {})
        if not isinstance(catalog.get("leagues"), list):
            raise ValueError("Catalogue missing")
        listed = {x["league"] for x in catalog["leagues"]
                  if x.get("kind")=="game" and x.get("sport")=="soccer"}
        order = [l for l in dino.LEAGUES if l in listed]
        if not order:
            raise ValueError("No supported league in provider catalogue")
        rotation = (int(slot.timestamp()) // 1800 * 5) % len(order)
        order = order[rotation:] + order[:rotation]
        cap, slots_left, reset = credit.budget_for(stamp, left)
        report.update(budget=cap, credits_remaining=left, slots_remaining=slots_left,
                      monthly_reserve=credit.RESERVE, reset_utc=reset.isoformat(),
                      leagues_available=len(order))
        if cap == 0:
            return [], dict(report, status="cooldown", reason="Monthly credit reserve or pacing")
        stop = set()

        def phase(begin, finish, phase_cap, label, phase_order):
            nonlocal left
            if begin >= finish or phase_cap <= 0:
                return
            used = 0
            pending = []
            def room():
                return min(phase_cap-used, cap-report["credits"], left-credit.RESERVE)
            def allowed():
                if time.monotonic()-start >= credit.SOFT_SECONDS:
                    stop.add("Time budget")
                    return False
                if dino.now() >= nxt:
                    stop.add("Collection slot ended")
                    return False
                if room() <= 0:
                    stop.add("Credit budget")
                    return False
                return True

            def page(params, visited):
                nonlocal left, used
                limit = params["limit"]
                body, new_left = dino.request(s, "/odds", params)
                received = dino.now()
                events = body.get("events")
                if not isinstance(events, list) or len(events) > limit:
                    raise ValueError("Invalid response count")
                as_of = dino.parse_ts(body["as_of"])
                if not received-timedelta(minutes=5) <= as_of <= received+timedelta(seconds=30):
                    raise ValueError("Stale or future API snapshot")
                spent = left-new_left
                if not 0 <= spent <= limit or spent < len(events):
                    raise ValueError("Unexpected credit change")
                left = new_left
                used += spent
                report["credits"] += spent
                report[label+"_credits"] += spent
                report["credits_remaining"] = left
                report["pages_queried"] += 1
                league = params["league"]
                queried.add(league)
                report["phase_pages"][label] = report["phase_pages"].get(label, 0)+1
                for e in events:
                    try:
                        ident = e["id"]
                        if not isinstance(ident, str):
                            raise ValueError("Invalid event ID")
                        ko = dino.parse_ts(e["start_time"])
                        if not begin <= ko < finish:
                            raise ValueError("Outside requested window")
                        row = dino.adapt(e, league, as_of, received)
                    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                        row = None
                    if not row:
                        report["held"] += 1
                        continue
                    if ident in raw_ids or row[0]["event_id"] in seen:
                        raise ValueError("Duplicate event in pages")
                    raw_ids.add(ident)
                    seen[row[0]["event_id"]] = row
                    report[label+"_fixtures"] += 1
                    if any(o[2]=="Over 1.5" for o in row[1]) and any(o[2]=="Under 1.5" for o in row[1]):
                        report["over15_complete"] += 1
                cursor = body.get("next_cursor")
                if cursor is not None:
                    if not isinstance(cursor, str) or not cursor or cursor in visited:
                        raise ValueError("Invalid pagination cursor")
                    visited.add(cursor)
                    pending.append((dict(params, cursor=cursor), visited))

            # First page across the leagues, before extending any league.
            for league in phase_order:
                if not allowed():
                    return
                limit = min(credit.FIRST_PAGE, room())
                page({"league":league, "books": dino.BOOK,
                      "markets":"total,moneyline_3way", "period":"game",
                      "alternates":"true", "status":"scheduled",
                      "start_after":begin.isoformat(),
                      "start_before":(finish-timedelta(microseconds=1000)).isoformat(),
                      "limit":limit}, set())
                report["phase_first_pass"].setdefault(label, []).append(league)
            if label == "near":
                report["near_first_pass_complete"] = True
            # Keep original page size and filters for each cursor.
            while pending:
                if not allowed():
                    return
                params, visited = pending.pop(0)
                if params["limit"] > room():
                    stop.add("Remaining credits below cursor page size")
                    continue
                page(params, visited)

        report["near_first_pass_complete"] = False
        near_order = prioritized_order(DB, stamp, near_end, order)
        phase(stamp, near_end, cap, "near", near_order)
        # No later calls until near-term first pages have all been checked.
        later_cap, reserved = cap-report["credits"], 0
        report.update(later_budget=later_cap, planned_supplement_reserve=reserved)
        if report["near_first_pass_complete"] and later_cap:
            phase(near_end, end, later_cap, "later", order)
        report["later_first_pass_complete"] = len(report["phase_first_pass"].get("later", []))==len(order)
        report["unused_slot_credits"] = cap-report["credits"]
        rows = list(seen.values())
        report.update(fixtures=len(rows), odds=sum(len(r[1]) for r in rows),
                      leagues_queried=len(queried), coverage_notes=sorted(stop))
        if not rows:
            report.update(status="cooldown", reason="No usable fixtures in scanned windows")
        return rows, report
    finally:
        s.close()



def get_attempt(db,slot):
    with closing(v14.open_db(db)) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone():
            return None
        row=c.execute("SELECT state,created_utc,report FROM "+TABLE+" WHERE slot=?",(slot.isoformat(),)).fetchone()
    return None if row is None else (row[0],row[1],json.loads(row[2]) if row[2] else None)


def reserve(db,stamp):
    slot=slot_for(stamp)
    with closing(v14.open_db(db,"rw")) as c,c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("CREATE TABLE IF NOT EXISTS "+TABLE+" (slot TEXT PRIMARY KEY,state TEXT NOT NULL,created_utc TEXT NOT NULL,report TEXT)")
        if c.execute("SELECT 1 FROM "+TABLE+" WHERE slot=?",(slot.isoformat(),)).fetchone():
            return False
        c.execute("INSERT INTO "+TABLE+" VALUES(?,?,?,NULL)",(slot.isoformat(),"reserved",stamp.isoformat()))
    return True


def complete(db,slot,report):
    with closing(v14.open_db(db,"rw")) as c,c:
        r=c.execute("UPDATE "+TABLE+" SET state='complete', report=? WHERE slot=? AND state='reserved'",
                    (json.dumps(report,sort_keys=True),slot.isoformat()))
        if r.rowcount!=1:
            raise RuntimeError("Missing durable reservation")


def cooldown(stamp,attempt):
    previous=attempt[2] if attempt else None
    return {"status":"cooldown","reason":("This 30-minute slot already completed." if previous else
            "This 30-minute slot has an existing attempt, possibly interrupted. No retry or new odds requests."),
            "fixtures":0,"credits":0,"v18":True,"next_refresh_utc":(slot_for(stamp)+STEP).isoformat(),
            "previous_cycle":previous}


def collect_reserved(db,key,slot,stamp):
    attempt=get_attempt(db,slot)
    if slot!=slot_for(stamp) or not attempt or attempt[0]!="reserved":
        raise RuntimeError("Invalid or expired durable refresh reservation")
    age=stamp-dino.parse_ts(attempt[1])
    if not timedelta(0)<=age<=timedelta(minutes=3):
        raise RuntimeError("Reservation expired")
    if not key:
        raise RuntimeError("Missing provider configuration")
    with patch.object(v14,"BASE_FETCH",collect_pages),patch.object(credit,"budget_for",budget_for),patch(__name__+".DB",db):
        rows,report=v14.fetch(key,stamp)
    if report["status"] not in ("ok","cooldown"):
        raise RuntimeError("Collection failed")
    if rows:
        dino.persist(db,rows)
    complete(db,slot,report)
    return report


def child(slot_text):
    if os.getenv("RENDER","").lower()!="true" or not (ROOT/"data"/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only write")
    try:
        report=collect_reserved(DB,os.getenv("DINO_API_KEY",""),dino.parse_ts(slot_text),dino.now())
    except Exception as exc:
        report=credit.failure(exc)
    print(PREFIX+json.dumps(report,sort_keys=True),flush=True)


def run_child(slot):
    try:
        p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--fixture-child",slot.isoformat()],
                         cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                         timeout=85,encoding="utf-8",errors="replace")
        lines=[x[len(PREFIX):] for x in p.stdout.splitlines() if x.startswith(PREFIX)]
        if p.returncode or len(lines)!=1:
            raise RuntimeError("Refresh subprocess failed")
        return json.loads(lines[0])
    except Exception as exc:
        return credit.failure(exc)


def execute_refresh(job="fixtures"):
    """Persist one reservation before requesting odds. Both UI buttons and
    automatic workflows share this ledger, including across process restarts."""
    import football_cloud_free as free
    import football_cloud_jobs_v3 as jobs
    if not os.getenv("DINO_API_KEY"):
        raise RuntimeError("Provider configuration missing")
    with free.transaction() as pg:
        remote=free.inventory(pg)
        jobs.hydrate_scope(pg,remote,"fixtures")
        stamp=dino.now();slot=slot_for(stamp)
        attempt=get_attempt(DB,slot)
        if attempt:
            report=cooldown(stamp,attempt);changed=0
        else:
            if not reserve(DB,stamp):
                raise RuntimeError("Reservation conflict")
            changed=jobs.persist_scope(pg,remote,"fixtures")
            if changed!=1:
                raise RuntimeError("Reservation persistence not confirmed")
            report=None
    if report is None:
        # The prior transaction has committed. An error here leaves the
        # one-attempt reservation durable even if provider credit was spent.
        with free.transaction() as pg:
            remote=free.inventory(pg)
            jobs.hydrate_scope(pg,remote,"fixtures")
            report=run_child(slot)
            if report.get("status") not in ("ok","cooldown"):
                raise RuntimeError("Refresh not confirmed; reservation retained until next slot")
            attempt=get_attempt(DB,slot)
            if not attempt or attempt[0]!="complete" or attempt[2]!=report:
                raise RuntimeError("Refresh receipt mismatch")
            changed+=jobs.persist_scope(pg,remote,"fixtures")
    result="Cloud job committed to Neon: "+job+" | "+json.dumps({**report,"updated_files":int(changed>0)},sort_keys=True)
    print(result,flush=True)
    return result


def latest_v18_report(db):
    with closing(v14.open_db(db)) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone():
            return None
        row=c.execute("SELECT report FROM "+TABLE+" WHERE state='complete' ORDER BY slot DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None


def configure_frontend():
    import football_cloud_controls_v12 as controls
    if getattr(controls.panel,"_v18",False):
        return
    v14.configure_controls()
    controls.JOBS["fixtures"]=("Refresh verified fixtures & odds","One shared 30-minute refresh slot; maximum 10 credits and monthly pacing.")
    controls.JOBS.pop(v14.JOB,None)
    panel=controls.panel
    def refreshed(*a,**k):
        return panel(*a,**k).replace("scheduled collection per six-hour slot plus one optional supplemental request within unused slot credits.","one shared 30-minute slot, automatic or manual, with monthly credit pacing and no extra supplemental allowance.")
    refreshed._v18=True
    controls.panel=refreshed
    summary=controls.summary
    def result(job,report,error=None):
        html=summary(job,report,error)
        if not error and job=="fixtures" and report.get("v18"):
            html=html.replace("Next scheduled fixture slot:","Next refresh slot:")
        return html
    controls.summary=result


def configure_backend():
    import football_cloud_jobs_v3 as jobs
    old=jobs.execute_job
    if getattr(old,"_v18",False):
        return
    def run(job):
        return execute_refresh() if job=="fixtures" else old(job)
    run._v18=True
    jobs.execute_job=run
    # V14's server wrapper delegates this old route; it is now the same slot
    # and cannot charge a second time, even with an older Vercel client.
    v14.execute_manual=lambda:execute_refresh(v14.JOB)
    old_latest=v14.latest_report
    def latest(db):
        return latest_v18_report(db) or old_latest(db)
    v14.latest_report=latest
    old_card=v17.scan_card
    def card(report):
        html=old_card(report).replace("V17 · Collection coverage","V18 · Collection coverage").replace("No V17 collection report yet.","No V18 collection report yet.").replace("No completed V17 scan yet.","No completed V18 scan yet.")
        last=(report or {}).get("collection") or {}
        if last and not last.get("v18"):
            html=html.replace("V18 · Collection coverage","Collection coverage · earlier scan")
        if last.get("v18"):
            html=html.replace("Supplemental availability is checked separately against the durable reservation and current quota.","One shared 30-minute refresh attempt; no extra supplemental charge.")
            pos=html.find("</h2>")+5
            html=html[:pos]+"<p>Automatic and manual refresh share the same quota and durable attempt ledger. Near window: next three hours. Remaining credits: "+str(last.get("credits_remaining","unknown"))+".</p>"+html[pos:]
        return html
    v17.scan_card=card


def serve():
    configure_backend()
    v17.configure_backend()
    render=v17.v16.render
    def refreshed_render(*args,**kwargs):
        return render(*args,**kwargs).replace("Full-time real-football research · V17","Full-time real-football research · V18")
    v17.v16.render=refreshed_render
    print("V18: shared half-hour refresh slots, monthly reserve, durable one-attempt ledger.",flush=True)
    v17.serve()


def workflow_patch(old):
    import football_cloud_jobs_v3 as jobs
    import football_cloud_record_v5 as record
    import football_cloud_history_v9 as history
    base=history.patch_workflow(record.workflow_v5(record.workflow_v4(jobs.WORKFLOW)))
    new=base.replace("          - all\n","          - all\n          - fixtures-only\n",1)
    new=new.replace("    - cron: '17 */6 * * *'","    - cron: '17 */6 * * *'\n    - cron: '47 * * * *'\n    - cron: '17 1-5,7-11,13-17,19-23 * * *'",1)
    new=new.replace("github.event_name == 'schedule' && 'all' || inputs.job","github.event_name == 'schedule' && (github.event.schedule == '17 */6 * * *' && 'all' || 'fixtures-only') || inputs.job",1)
    new=new.replace("          run_job results || failed=1","          if [[ \"$RUN_MODE\" == fixtures-only ]]; then\n            run_job fixtures || failed=1\n            exit \"$failed\"\n          fi\n          run_job results || failed=1",1)
    if old==new:
        return old
    if old!=base:
        raise RuntimeError("Existing workflow differs from V9; no files changed. Send its YAML for a safe patch.")
    assert new.count("run_job fixtures")==2 and new.count("run_job history")==1
    return new


def install(root=ROOT):
    app=root/"app.py";flow=root/".github"/"workflows"/"football-auto-refresh.yml"
    # Validate both outputs before touching either project file.
    old=app.read_text(encoding="utf-8");old_flow=flow.read_text(encoding="utf-8")
    if SUFFIX in old:
        if old.count(SUFFIX)!=1 or not old.endswith(SUFFIX):
            raise RuntimeError("Unexpected V18 app wrapper placement")
        app_new=old
    else:
        if "_fr_mixed_v16()" not in old or "_fr_refresh_v18" in old:
            raise RuntimeError("V16 wrapper not found or unexpected V18 change; no files changed.")
        app_new=old+SUFFIX
    ast.parse(app_new)
    flow_new=workflow_patch(old_flow)
    plans=[(app,old,app_new,root/"data"/"app.pre-v18.py"),(flow,old_flow,flow_new,root/"data"/"football-auto-refresh.pre-v18.yml")]
    for p,before,after,backup in plans:
        if before!=after and backup.exists() and backup.read_text(encoding="utf-8")!=before:
            raise RuntimeError("Existing V18 backup conflict; no files changed")
    for p,before,after,backup in plans:
        if before!=after:
            backup.parent.mkdir(parents=True,exist_ok=True)
            backup.write_text(before,encoding="utf-8")
            tmp=p.with_name(p.name+".v18.tmp")
            tmp.write_text(after,encoding="utf-8")
            tmp.replace(p)
            print("Updated:",p.relative_to(root))
    print("V18 install complete; existing workflow secret, URL, history and grading retained.")


def selftest():
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from src.db import SCHEMA,_migrate
    t=datetime(2026,12,26,20,47,tzinfo=UTC)
    assert slot_for(t+timedelta(minutes=29))==t
    assert slot_for(t+STEP)==t+STEP
    jan=datetime(2027,1,1,0,17,tzinfo=UTC)
    assert budget_for(jan-timedelta(minutes=1),2500)[0]==0
    assert budget_for(jan,2500)[:2]==(1,1488)
    for balance in (0,49,50,51,100,2308,2500,10000):
        for stamp in (t,jan,jan+timedelta(days=29)):
            cap,n,_=budget_for(stamp,balance)
            assert 0<=cap<=CAP and cap*n<=max(0,balance-credit.RESERVE)
    cap,n,_=budget_for(t,2308)
    assert 1<=cap<=10
    left=2308;calls=[]
    keys=list(dino.LEAGUES)
    def total(line):
        return {"key":"total","line":line,"period":"game","paused":False,"updated_at":t.isoformat(),
                "outcomes":[{"side":"over","point":line,"price":"1.20"},{"side":"under","point":line,"price":"4.50"}]}
    def fake(s,route,p):
        nonlocal left
        if route=="/leagues":
            return {"leagues":[{"league":k,"kind":"game","sport":"soccer"} for k in keys]},left
        begin=dino.parse_ts(p["start_after"]);calls.append(p)
        i=100+keys.index(p["league"])*2
        events=[{"id":f"{i+j:032x}","sport":"soccer","kind":"game","league":p["league"],"status":"scheduled","live":False,
                 "start_time":(begin+timedelta(minutes=10+j)).isoformat(),"home":{"id":"h","name":f"Home {i+j}"},
                 "away":{"id":"a","name":f"Away {i+j}"},"books":[{"key":dino.BOOK,"markets":[total("0.5"),total("1.5")]}]} for j in range(p["limit"])]
        left-=len(events)
        return {"events":events,"as_of":t.isoformat(),"next_cursor":None},left
    class Session:
        def __init__(self):self.headers={}
        def close(self):pass
    with TemporaryDirectory() as td:
        db=Path(td)/"test.db"
        with closing(sqlite3.connect(db)) as c,c:
            c.executescript(SCHEMA);_migrate(c)
        assert reserve(db,t) and not reserve(db,t+timedelta(minutes=1))
        assert get_attempt(db,t)[0]=="reserved"
        with patch.dict(sys.modules,{"requests":SimpleNamespace(Session=Session)}),patch.object(dino,"request",fake),patch.object(dino,"now",lambda:t):
            report=collect_reserved(db,"synthetic-key",t,t)
            assert report["credits"]==cap and report["v18"] and report["v14"] and report["fixtures"]==cap
            assert report["credits_remaining"]==left and report["next_refresh_utc"]==(t+STEP).isoformat()
            assert latest_v18_report(db)==report
            n_calls=len(calls)
            try:
                collect_reserved(db,"synthetic-key",t,t)
            except RuntimeError:pass
            else:raise AssertionError("Repeated attempt allowed")
            assert len(calls)==n_calls
        with closing(sqlite3.connect(db)) as c:
            assert c.execute("SELECT COUNT(*) FROM fixtures").fetchone()[0]==cap
        assert reserve(db,t+STEP)
        assert not reserve(db,t+STEP+timedelta(minutes=1))
        assert cooldown(t+STEP,get_attempt(db,t+STEP))["credits"]==0
        # Reserved state survives a provider failure; a new attempt is forbidden.
        with patch.object(v14,"fetch",side_effect=RuntimeError("failed")):
            try:collect_reserved(db,"synthetic-key",t+STEP,t+STEP)
            except RuntimeError: pass
            else:raise AssertionError("Error swallowed")
        assert get_attempt(db,t+STEP)[0]=="reserved" and not reserve(db,t+STEP+timedelta(minutes=2))
        assert prioritized_order(db,t+STEP,t+timedelta(hours=3),keys)[0] in {p["league"] for p in calls}
        import football_cloud_jobs_v3 as jobs
        import football_cloud_record_v5 as record
        import football_cloud_history_v9 as history
        old=history.patch_workflow(record.workflow_v5(record.workflow_v4(jobs.WORKFLOW)))
        new=workflow_patch(old)
        assert "47 * * * *" in new and "17 1-5,7-11,13-17,19-23 * * *" in new
        assert workflow_patch(new)==new and "secrets.ENGINE_GATEWAY_KEY" in new
        try:workflow_patch(old+"\n# unexpected")
        except RuntimeError:pass
        else:raise AssertionError("Unknown workflow overwritten")
        p=Path(td);(p/"app.py").write_text("_fr_mixed_v16()\n")
        flow=p/".github"/"workflows"/"football-auto-refresh.yml";flow.parent.mkdir(parents=True);flow.write_text(old)
        install(p);install(p)
        assert (p/"app.py").read_text().endswith(SUFFIX) and flow.read_text()==new
    print("PASS: V18 slot pacing, monthly reserve, actual V14 parsing/persistence, durable duplicate/failure holds, prioritization, workflow and installer.")
    print("No live provider, GitHub Actions, Render or Neon tests performed.")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    a=p.add_mutually_exclusive_group(required=True)
    a.add_argument("--self-test",action="store_true");a.add_argument("--serve",action="store_true")
    a.add_argument("--install",action="store_true");a.add_argument("--fixture-child")
    args=p.parse_args()
    if args.self_test:selftest()
    elif args.install:install()
    elif args.serve:serve()
    else:child(args.fixture_child)


if __name__=="__main__":
    main()
