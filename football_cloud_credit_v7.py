"""V7: quota-aware real-football fixture collection for the existing cloud gateway.

Install beside football_cloud_insights_v6.py. Same route, credentials and workflow.
No live betting, model changes or additional scheduled jobs.
"""
from __future__ import annotations
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import football_cloud_dino_v4 as dino

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "real_football.db"
UTC = timezone.utc
STEP = timedelta(hours=6)
RESERVE = 50
CAP = 40
FIRST_PAGE = 2
SOFT_SECONDS = 48
PREFIX = "DINO_CREDIT_V7:"
TABLE = "dino_credit_audit_v7"


def slot_for(stamp):
    t = stamp.astimezone(UTC) - timedelta(minutes=17)
    return t.replace(hour=(t.hour // 6) * 6, minute=0, second=0,
                     microsecond=0) + timedelta(minutes=17)


def budget_for(stamp, remaining):
    """Conserve the known monthly allowance over the remaining schedule slots."""
    if type(remaining) is not int or remaining < 0:
        raise ValueError("Invalid credit balance")
    t = stamp.astimezone(UTC)
    reset = t.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    reset = (reset + timedelta(days=32)).replace(day=1)
    nxt = slot_for(t) + STEP
    # Count current collection plus future scheduled slots strictly before reset.
    count = 1
    while nxt < reset:
        count += 1
        nxt += STEP
    return min(CAP, max(0, (remaining - RESERVE) // count)), count, reset


def prior(path, slot):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                         (TABLE,)).fetchone():
            return None
        row = c.execute("SELECT report FROM " + TABLE + " WHERE slot=?",
                        (slot.isoformat(),)).fetchone()
        return json.loads(row[0]) if row else None


def remember(path, slot, report):
    # Gateway publishes the entire hydrated SQLite file only after child success.
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=rw", uri=True,
                                 timeout=10)) as c, c:
        c.execute("CREATE TABLE IF NOT EXISTS " + TABLE +
                  " (slot TEXT PRIMARY KEY, observed TEXT NOT NULL, report TEXT NOT NULL)")
        c.execute("INSERT INTO " + TABLE + " VALUES(?,?,?)",
                  (slot.isoformat(), dino.now().isoformat(), json.dumps(report, sort_keys=True)))


def collect(key, stamp, db):
    slot = slot_for(stamp)
    old = prior(db, slot)
    if old is not None:
        return {"status": "cooldown", "reason": "This six-hour slot already committed",
                "credits": 0, "fixtures": 0, "slot": slot.isoformat(),
                "next_refresh_utc": (slot + STEP).isoformat(),
                "previous_cycle": old}
    if not key:
        raise ValueError("Missing Dino API key")
    rows, report = fetch(key, stamp)
    if rows:
        dino.persist(db, rows)
    remember(db, slot, report)
    return report


def fetch(key, stamp):
    import requests
    start = time.monotonic()
    slot = slot_for(stamp)
    nxt = slot + STEP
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
                  later_credits=0, slot=slot.isoformat(), next_refresh_utc=nxt.isoformat())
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
        cap, slots_left, reset = budget_for(stamp, left)
        report.update(budget=cap, credits_remaining=left, slots_remaining=slots_left,
                      monthly_reserve=RESERVE, reset_utc=reset.isoformat(),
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
                return min(phase_cap-used, cap-report["credits"], left-RESERVE)
            def allowed():
                if time.monotonic()-start >= SOFT_SECONDS:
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
                limit = min(FIRST_PAGE, room())
                page({"league":league, "books": dino.BOOK,
                      "markets":"total,moneyline_3way", "period":"game",
                      "alternates":"true", "status":"scheduled",
                      "start_after":begin.isoformat(),
                      "start_before":(finish-timedelta(microseconds=1000)).isoformat(),
                      "limit":limit}, set())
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
        if report["near_first_pass_complete"] and report["credits"] < cap:
            phase(max(stamp,nxt), end,
                  min(cap-report["credits"], int(cap*.4)), "later")
        rows = list(seen.values())
        report.update(fixtures=len(rows), odds=sum(len(r[1]) for r in rows),
                      leagues_queried=len(queried), coverage_notes=sorted(stop))
        if not rows:
            report.update(status="cooldown", reason="No usable fixtures in scanned windows")
        return rows, report
    finally:
        s.close()


def failure(exc):
    # Preserve upstream error category but avoid revealing request headers or keys.
    try:
        import football_cloud_cycle_v2 as repair
        return {"status":"failed", "reason":repair.classify(exc)}
    except ImportError:
        return {"status":"failed", "reason":type(exc).__name__}


def fixture_child():
    if os.getenv("RENDER","").lower()!="true" or not (ROOT/"data"/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only write")
    try:
        report = collect(os.getenv("DINO_API_KEY",""), dino.now(), DB)
    except Exception as exc:
        report = failure(exc)
    print(PREFIX+json.dumps(report,sort_keys=True),flush=True)


def run_fixture():
    try:
        p = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--fixture-child"],
                           cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=85, encoding="utf-8", errors="replace")
        lines = [x[len(PREFIX):] for x in p.stdout.splitlines() if x.startswith(PREFIX)]
        if p.returncode or len(lines)!=1:
            raise RuntimeError("Fixture subprocess failed")
        return json.loads(lines[0])
    except Exception as exc:
        return failure(exc)


def serve():
    import football_cloud_insights_v6 as insights
    dino.run_fixture = run_fixture
    print("V7 quota-aware fixture coverage; V6 insights, recording and grading retained.", flush=True)
    insights.serve()


def selftest():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from types import SimpleNamespace
    from src.db import SCHEMA,_migrate
    t = datetime(2026,12,26,7,0,tzinfo=UTC)
    assert slot_for(t)==t.replace(hour=6,minute=17)
    assert slot_for(t.replace(hour=6,minute=16))==t.replace(hour=0,minute=17)
    assert budget_for(t,2411)[0]==40
    b,n,_=budget_for(datetime(2027,1,1,0,17,tzinfo=UTC),2500)
    assert n==124 and b==19 and b*n<=2450
    assert budget_for(t,50)[0]==0
    assert budget_for(t,49)[0]==0
    assert budget_for(datetime(2026,12,31,23,tzinfo=UTC),100)[1]==1
    nxt=slot_for(t)+STEP
    calls=[]
    left=2411
    def event(i, league, ko):
        return {"id":f"{i:032x}", "sport":"soccer", "kind":"game", "league":league,
                "status":"scheduled", "live":False, "start_time":ko.isoformat(),
                "home":{"id":"h","name":f"Club {i} H"}, "away":{"id":"a","name":f"Club {i} A"},
                "books":[{"key":dino.BOOK,"markets":[{"key":"total","line":"1.5","period":"game",
                    "paused":False,"updated_at":t.isoformat(),"outcomes":[
                    {"side":"over","point":"1.5","price":"1.25"},
                    {"side":"under","point":"1.5","price":"4.1"}]}]}]}
    def fake(session, route, params):
        nonlocal left
        calls.append((route,dict(params)))
        if route=="/leagues":
            return {"leagues":[{"league":l,"sport":"soccer","kind":"game"}
                    for l in ("epl","efl_champ")]},left
        league=params["league"]; begin=dino.parse_ts(params["start_after"])
        i=100 if league=="epl" else 200
        later=begin>=nxt
        if later:
            events=[event(i+10,league,begin+timedelta(minutes=10))]
            cursor=None
        elif "cursor" in params:
            original=next(p for r,p in calls if r=="/odds" and p["league"]==league and "cursor" not in p)
            assert {k:v for k,v in params.items() if k!="cursor"}==original
            events=[event(i+3,league,begin+timedelta(minutes=30))]
            cursor=None
        else:
            events=[event(i+1,league,begin+timedelta(minutes=10)),event(i+2,league,begin+timedelta(minutes=20))]
            cursor="next-"+league
        assert len(events)<=params["limit"]
        left-=len(events)
        return {"events":events,"as_of":t.isoformat(),"next_cursor":cursor},left
    fake_requests=SimpleNamespace(Session=lambda: SimpleNamespace(headers={},close=lambda:None))
    with patch.dict(sys.modules, {"requests":fake_requests}), TemporaryDirectory() as td:
        db=Path(td)/"sample.db"
        with closing(sqlite3.connect(db)) as c,c:
            c.executescript(SCHEMA); _migrate(c)
            c.execute("INSERT INTO team_matches(event_id) VALUES('protected')")
        with patch.object(dino,"request",fake),patch.object(dino,"now",lambda:t):
            r=collect("synthetic-key",t,db)
            assert r["near_fixtures"]==6 and r["later_fixtures"]==2 and r["credits"]==8, r
            assert r["over15_complete"]==8 and r["odds"]==16, r
            assert r["near_first_pass_complete"] and r["leagues_queried"]==2
            assert r["credits_remaining"]==2403
            n_calls=len(calls)
            repeat=collect("",t+timedelta(minutes=10),db)
            assert repeat["status"]=="cooldown" and repeat["credits"]==0 and len(calls)==n_calls
            assert prior(db,slot_for(t))==r
        odds_calls=[p for route,p in calls if route=="/odds"]
        assert all("cursor" not in p for p in odds_calls[:2])
        assert all(dino.parse_ts(p["start_after"])<nxt for p in odds_calls[:4])
        assert all(dino.parse_ts(p["start_after"])>=nxt for p in odds_calls[4:])
        with closing(sqlite3.connect(db)) as c:
            assert c.execute("SELECT COUNT(*) FROM fixtures").fetchone()==(8,)
            assert c.execute("SELECT COUNT(*) FROM odds").fetchone()==(16,)
            assert c.execute("SELECT COUNT(*) FROM team_matches").fetchone()==(1,)
            assert c.execute("SELECT COUNT(*) FROM "+TABLE).fetchone()==(1,)
        # Unexpected quota changes must fail, never persist.
        with patch.object(dino,"now",lambda:t),patch.object(dino,"request",
                          lambda s,r,p: ({"leagues":[{"league":"epl","sport":"soccer","kind":"game"}]},2500)
                          if r=="/leagues" else ({"events":[],"as_of":t.isoformat()},2490)):
            try: fetch("synthetic-key",t)
            except ValueError: pass
            else: raise AssertionError("Quota mismatch accepted")
    print("PASS: UTC reset and slot boundaries, dynamic credit budget, reserve, near-first coverage, cursor consistency, exact market import, duplicate-slot skip, history retained, quota mismatch rejected.")
    print("Live Dino/Render/Neon not tested here.")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    m=parser.add_mutually_exclusive_group(required=True)
    for flag in ("self-test","serve","fixture-child"):
        m.add_argument("--"+flag,action="store_true")
    a=parser.parse_args()
    if a.self_test:selftest()
    elif a.serve:serve()
    else:fixture_child()
