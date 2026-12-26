"""V17: broader quota-aware full-time fixture coverage, with source diagnostics.
Uses existing V14 source adaptation and quota, V16 models and authentication.
No new leagues approved, no booking, no lower probability or freshness gate.
"""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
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
import football_cloud_mixed_v16 as v16

ROOT = Path(__file__).resolve().parent
UTC = timezone.utc
MODE = "scheduled"

def later_allocation(cap, spent, mode):
    """Keep an optional ten-credit supplement when the existing slot permits.
    Near phase retains priority, and can consume the entire allocation.
    Manual calls are already capped by their durable V14 reservation.
    """
    if type(cap) is not int or type(spent) is not int or not 0 <= spent <= cap <= credit.CAP:
        raise ValueError("Invalid credit accounting")
    if mode not in ("scheduled", "manual"):
        raise ValueError("Invalid collection mode")
    remaining = cap-spent
    reserved = min(10, remaining, max(0, cap-20)) if mode == "scheduled" else 0
    # Do not reduce the original V7 later allocation, even with a small budget.
    reserved = min(reserved, remaining-min(remaining, int(cap*.4)))
    return remaining-reserved, reserved

# V7 paging and source gates retained; only allocation and phase audit change.
def collect_pages(key, stamp):
    import requests
    start = time.monotonic()
    slot = credit.slot_for(stamp)
    nxt = slot + credit.STEP
    # Scope to source-displayed today + tomorrow in Nigeria.
    end = datetime.combine(stamp.astimezone(dino.WAT).date()+timedelta(days=2),
                           datetime.min.time(), dino.WAT).astimezone(UTC)
    near_end = min(nxt, end)
    seen = {}
    raw_ids = set()
    queried = set()
    s = requests.Session()
    s.headers.update({"Authorization":"Bearer "+key, "Accept":"application/json"})
    report = dict(status="ok", fixtures=0, odds=0, credits=0, held=0,
                  leagues_queried=0, pages_queried=0, near_fixtures=0,
                  later_fixtures=0, over15_complete=0, near_credits=0,
                  later_credits=0, v17=True, phase_first_pass={}, phase_pages={}, slot=slot.isoformat(), next_refresh_utc=nxt.isoformat())
    try:
        catalog, left = dino.request(s, "/leagues", {})
        if not isinstance(catalog.get("leagues"), list):
            raise ValueError("Catalogue missing")
        listed = {x["league"] for x in catalog["leagues"]
                  if x.get("kind")=="game" and x.get("sport")=="soccer"}
        order = [l for l in dino.LEAGUES if l in listed]
        if not order:
            raise ValueError("No supported league in provider catalogue")
        rotation = (int(slot.timestamp()) // 21600 * 5) % len(order)
        order = order[rotation:] + order[:rotation]
        cap, slots_left, reset = credit.budget_for(stamp, left)
        report.update(budget=cap, credits_remaining=left, slots_remaining=slots_left,
                      monthly_reserve=credit.RESERVE, reset_utc=reset.isoformat(),
                      leagues_available=len(order))
        if cap == 0:
            return [], dict(report, status="cooldown", reason="Monthly credit reserve or pacing")
        stop = set()

        def phase(begin, finish, phase_cap, label):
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
            for league in order:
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
        phase(stamp, near_end, cap, "near")
        # No later calls until near-term first pages have all been checked.
        later_cap, reserved = later_allocation(cap, report["credits"], MODE)
        report.update(later_budget=later_cap, planned_supplement_reserve=reserved)
        if report["near_first_pass_complete"] and later_cap:
            phase(max(stamp,nxt), end, later_cap, "later")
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



def child(mode):
    global MODE
    MODE=mode
    v14.BASE_FETCH=collect_pages
    v14.child(mode)


def run_fixture(mode="scheduled"):
    try:
        p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--fixture-child",mode],
                         cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                         timeout=85,encoding="utf-8",errors="replace")
        lines=[x[len(v14.PREFIX):] for x in p.stdout.splitlines() if x.startswith(v14.PREFIX)]
        if p.returncode or len(lines)!=1:
            raise RuntimeError("V17 fixture subprocess failed")
        return json.loads(lines[0])
    except Exception as exc:
        return credit.failure(exc)


def source_inventory(db, settings, stamp, model):
    """Explain missing coverage; never convert non-Dino/stale rows into picks."""
    max_age=timedelta(minutes=min(30,max(1,int(os.getenv("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30")))))
    today=stamp.astimezone(v16.WAT).date()
    days={today} if settings.window=="today" else {today+timedelta(days=1)} if settings.window=="tomorrow" else {today,today+timedelta(days=1)}
    out=defaultdict(Counter)
    with closing(v16.open_db(db)) as c:
        for row in c.execute("SELECT event_id,competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE status='not start'"):
            try:
                kickoff=v16.ts(row[4])
            except (ValueError,TypeError,OverflowError):
                continue  # date cannot be attributed to the requested window
            if kickoff<=stamp or kickoff.astimezone(v16.WAT).date() not in days:
                continue
            league=str(row[1] or "Unknown competition")
            out[league]["saved"]+=1
            try:
                f,reason=v16.identity(row,stamp,max_age,model)
                category="fresh_identity" if f is not None else "non_dino" if reason=="Non-Dino or unverified source" else "stale" if reason=="Stale fixture snapshot" else "identity_held"
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
                category="identity_held"
            out[league][category]+=1
    return {k:dict(v) for k,v in sorted(out.items())}


def scan_card(report):
    html='<section class="card"><h2>V17 · Collection coverage</h2>'
    if not report:
        return html+'<p>No completed V17 scan yet. Run the existing scheduled fixture collection when its slot opens.</p></section>'
    last=report.get("collection")
    if last and last.get("v17"):
        phases=last.get("phase_first_pass",{})
        count=last.get("leagues_available",0)
        html+='<p>Last scan: '+escape(str(last.get("observed_utc","Unknown")))+' · first pages checked: near '+str(len(phases.get("near",[])))+'/'+str(count)+', later '+str(len(phases.get("later",[])))+'/'+str(count)+'.</p>'
        html+='<p>Scan allocation: '+str(last.get("budget",0))+' credits · used: '+str(last.get("credits",0))+' · later allocation: '+str(last.get("later_budget",0))+' · unused in this scan: '+str(last.get("unused_slot_credits",0))+'. Supplemental availability is checked separately against the durable reservation and current quota.</p>'
        notes=last.get("coverage_notes",[])
        if notes:
            html+='<p>Collection limits: '+escape(", ".join(map(str,notes)))+'.</p>'
    else:
        html+='<p>No V17 collection report yet. Existing stored fixtures are still subject to V16 verification.</p>'
    html+='<p>Saved rows are not a provider fixture count. Non-Dino rows can overlap with verified rows or be old records; none are promoted by this audit.</p>'
    html+='<div style="overflow-x:auto"><table><thead><tr><th>Stored competition</th><th>Saved</th><th>Fresh identity</th><th>Other source</th><th>Stale</th><th>Identity held</th></tr></thead><tbody>'
    for league,vals in report.get("source_inventory",{}).items():
        html+='<tr><td>'+escape(league)+'</td>'+''.join('<td>'+str(vals.get(k,0))+'</td>' for k in ("saved","fresh_identity","non_dino","stale","identity_held"))+'</tr>'
    html+='</tbody></table></div><p class="muted">Fresh identity does not imply complete markets or sufficient team history. See market holds above.</p></section>'
    return html


def configure_backend():
    v14.run_fixture=run_fixture
    v14.BASE_FETCH=collect_pages
    previous_candidates=v16.eligible_candidates
    previous_render=v16.render
    if getattr(previous_candidates,"_v17",False):
        return
    def candidates(db,settings,stamp,history=None,clock=None):
        h=history or v16.load_histories(db,stamp)
        rows,report=previous_candidates(db,settings,stamp,history=h,clock=clock)
        # Supplemental diagnostic failure must not block the original preview.
        try:
            report["source_inventory"]=source_inventory(db,settings,stamp,h[0])
            report["collection"]=v14.latest_report(db)
        except Exception as exc:
            print("V17 coverage diagnostic unavailable:",type(exc).__name__,flush=True)
        return rows,report
    def render(settings,rows=None,report=None,error=None):
        html=previous_render(settings,rows,report,error)
        html=html.replace("Full-time real-football research · V16","Full-time real-football research · V17")
        if report is not None:
            marker='<section class="card"><h2>Model evidence'
            html=html.replace(marker,scan_card(report)+marker,1)
        return html
    candidates._v17=True
    v16.eligible_candidates=candidates
    v16.render=render


def serve():
    configure_backend()
    print("V17: broader later-window coverage within the existing credit cap; V16 preview and source gates retained.",flush=True)
    v16.serve()


def selftest():
    from types import SimpleNamespace
    from tempfile import TemporaryDirectory
    from src.db import SCHEMA,_migrate
    # Verify all possible allocations and reservation boundaries.
    for cap in range(credit.CAP+1):
        for spent in range(cap+1):
            for mode in ("scheduled","manual"):
                later,reserved=later_allocation(cap,spent,mode)
                assert later>=min(cap-spent,int(cap*.4))
                assert 0<=reserved<=10 and spent+later+reserved==cap
                if mode=="manual":
                    assert reserved==0
    assert later_allocation(40,0,"scheduled")== (30,10)
    assert later_allocation(40,6,"scheduled")== (24,10)
    assert later_allocation(19,0,"scheduled")== (19,0)
    assert later_allocation(10,0,"manual")== (10,0)
    t=datetime(2026,12,26,19,5,tzinfo=UTC)
    nxt=credit.slot_for(t)+credit.STEP
    keys=list(dino.LEAGUES)
    left=2400
    calls=[]
    def total(line):
        return {"key":"total","line":line,"period":"game","paused":False,"updated_at":t.isoformat(),
                "outcomes":[{"side":"over","point":line,"price":"1.20"},{"side":"under","point":line,"price":"4.50"}]}
    def event(i,league,start):
        return {"id":f"{i:032x}","sport":"soccer","kind":"game","league":league,
                "status":"scheduled","live":False,"start_time":start.isoformat(),
                "home":{"id":"h","name":f"Home {i}"},"away":{"id":"a","name":f"Away {i}"},
                "books":[{"key":dino.BOOK,"markets":[total("0.5"),total("1.5")]}]}
    def fake(s,route,p):
        nonlocal left
        if route=="/leagues":
            return {"leagues":[{"league":k,"kind":"game","sport":"soccer"} for k in keys]},left
        begin=dino.parse_ts(p["start_after"])
        calls.append((p["league"],begin,p["limit"]))
        # Empty near window; each later league has two priced events.
        i=100+keys.index(p["league"])*2
        rows=[] if begin<nxt else [event(i+j,p["league"],begin+timedelta(minutes=10+j)) for j in range(p["limit"])]
        left-=len(rows)
        return {"events":rows,"as_of":t.isoformat(),"next_cursor":None},left
    class Session:
        def __init__(self):self.headers={}
        def close(self):pass
    with patch.dict(sys.modules,{"requests":SimpleNamespace(Session=Session)}),patch.object(dino,"request",fake),patch.object(dino,"now",lambda:t),patch.object(v14,"BASE_FETCH",collect_pages),TemporaryDirectory() as td:
        db=Path(td)/"test.db"
        with closing(sqlite3.connect(db)) as c,c:
            c.executescript(SCHEMA);_migrate(c)
        r=v14.scheduled("synthetic-key",t,db)
        assert r["v14"] and r["v17"] and r["near_first_pass_complete"],r
        assert r["credits"]==30 and r["later_fixtures"]==30 and r["over15_complete"]==30,r
        assert r["unused_slot_credits"]==10 and r["planned_supplement_reserve"]==10,r
        assert len(r["phase_first_pass"]["near"])==len(keys)
        assert len(r["phase_first_pass"]["later"])==15
        assert not r["later_first_pass_complete"]
        assert v14.latest_report(db)["v17"]
        n=len(calls)
        assert v14.scheduled("synthetic-key",t,db)["status"]=="cooldown" and len(calls)==n
        # Reserve remains usable after 30 minutes in this original slot.
        assert v14.manual_plan(db,t+timedelta(minutes=31))["reserved_credits"]==10
        # V16 model-identity gates still used, even for source diagnostics.
        with closing(sqlite3.connect(db)) as c:
            assert c.execute("SELECT COUNT(*) FROM fixtures").fetchone()[0]==30
            assert c.execute("SELECT COUNT(*) FROM odds").fetchone()[0]==120
        # No actual model is needed to verify the read-only category summation.
        with patch.object(v16,"identity",return_value=(None,"Non-Dino or unverified source")):
            inv=source_inventory(db,v16.Settings(window="both"),t,None)
        assert sum(x.get("non_dino",0) for x in inv.values())==30
        assert sum(x["saved"] for x in inv.values())==30
        html=scan_card({"source_inventory":inv,"collection":r})
        assert "Other source" in html and "30" in html and "V17" in html
    print("PASS: exhaustive slot allocation, near-first paging, 30 vs 16 later events in a synthetic empty-near scan, reserve, same-slot skip, V14 persistence, read-only source diagnostics.")
    print("Live provider, user history, Render and Neon not tested. No new league or model promotion.")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    actions=parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--self-test",action="store_true")
    actions.add_argument("--serve",action="store_true")
    actions.add_argument("--fixture-child",choices=("scheduled","manual"))
    a=parser.parse_args()
    if a.self_test:selftest()
    elif a.serve:serve()
    else:child(a.fixture_child)


if __name__=="__main__":
    main()
