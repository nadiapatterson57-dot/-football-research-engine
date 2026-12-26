"""Dino fixtures for the existing cloud research dashboard. No share codes or bets.
Install alongside football_cloud_jobs_v3.py. Preview is read-only.
"""
from __future__ import annotations
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import getpass
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "real_football.db"
UTC = timezone.utc
WAT = timezone(timedelta(hours=1))
BASE = "https://api.dino.markets/v2"
BOOK = "sportybet_ng"
PREFIX = "DINO_FIXTURE_V4:"
# Exact provider catalogue supplied by the user; match existing history buckets.
LEAGUES = {
    "epl": ("England", "Premier League"),
    "efl_champ": ("England", "Championship"),
    "england_league1": ("England", "League One"),
    "england_league2": ("England", "League Two"),
    "england_national_league": ("England", "National League"),
    "germany_bundesliga": ("Germany", "Bundesliga"),
    "germany_bundesliga2": ("Germany", "2. Bundesliga"),
    "spain_la_liga": ("Spain", "Primera Division"),
    "spain_segunda_division": ("Spain", "Segunda Division"),
    "italy_serie_a": ("Italy", "Serie A"),
    "italy_serie_b": ("Italy", "Serie B"),
    "france_ligue_one": ("France", "Ligue 1"),
    "france_ligue_two": ("France", "Ligue 2"),
    "netherlands_eredivisie": ("Netherlands", "Eredivisie"),
    "portugal_primeira_liga": ("Portugal", "Primeira Liga"),
    "belgium_first_div": ("Belgium", "Jupiler Pro League"),
    "spl": ("Scotland", "Premiership"),
    "greece_super_league": ("Greece", "Super League"),
    "turkey_super_league": ("Turkey", "Super Lig"),
}
# Exact name equivalence observed in the API sample, to existing engine alias.
ALIASES = {("epl", "Brighton and Hove Albion"): "Brighton"}

def now():
    return datetime.now(UTC)

def parse_ts(s):
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("Timezone missing")
    return d.astimezone(UTC)

def integer_header(response, name):
    s = response.headers.get(name, "")
    if not s.isdecimal():
        raise ValueError("Credit header missing")
    return int(s)

def request(session, route, params):
    r = session.get(BASE + route, params=params, timeout=(5, 12), allow_redirects=False)
    if r.status_code != 200:
        raise RuntimeError("Provider HTTP " + str(r.status_code))
    remaining = integer_header(r, "x-requests-remaining")
    data = r.json()
    if not isinstance(data, dict):
        raise ValueError("Malformed API object")
    return data, remaining

def adapt(e, league, as_of, received):
    """Internal schema bridge, NOT native SportyBet IDs; never eligible for booking."""
    from src.normalize import normalize, odds_rows
    from src.fixture_identity import fixture_history_competition
    if (e.get("sport"), e.get("kind"), e.get("league"), e.get("status"), e.get("live")) != ("soccer","game",league,"scheduled",False):
        return None
    ident = e.get("id")
    if not isinstance(ident, str) or not re.fullmatch(r"[a-f0-9]{32}", ident):
        return None
    kickoff = parse_ts(e["start_time"])
    if kickoff <= received:
        return None
    names = [e[s]["name"] for s in ("home","away")]
    if any(not isinstance(x,str) or not x.strip() for x in names) or names[0].casefold()==names[1].casefold():
        return None
    h,a = [ALIASES.get((league,n),n) for n in names]
    books = [b for b in e["books"] if b.get("key")==BOOK]
    if len(books)!=1:
        return None
    by_key = {}
    for m in books[0]["markets"]:
        if m.get("period") != "game":
            continue
        key = m.get("key")
        if key=="moneyline_3way" and m.get("line") is None:
            specs = ("1","1X2","",{"home":("Home","1"),"draw":("Draw","2"),"away":("Away","3")})
        elif key=="total" and str(m.get("line")) in ("1.5","2.5"):
            line=str(m["line"])
            specs = ("18","Over/Under","total="+line,{"over":("Over "+line,"12"),"under":("Under "+line,"13")})
        else:
            continue
        mid,desc,spec,expected=specs
        group=(mid,spec)
        if group in by_key:
            by_key[group]=None
            continue
        by_key[group]=None
        if m.get("paused") is not False:
            continue
        stamp=parse_ts(m["updated_at"])
        if stamp > received+timedelta(seconds=30) or stamp>as_of+timedelta(seconds=30):
            continue
        # updated_at means last change, not necessarily last observation.
        outcomes=[]
        found=set()
        for o in m["outcomes"]:
            side=o.get("side")
            if side not in expected or side in found:
                break
            try:
                price=float(o["price"])
            except (ValueError,TypeError,KeyError,OverflowError):
                break
            if not math.isfinite(price) or price<=1:
                break
            if key=="total":
                try:
                    if Decimal(str(o["point"]))!=Decimal(line):
                        break
                except (InvalidOperation,KeyError):
                    break
            else:
                wanted = e.get(side,{}).get("id") if side!="draw" else None
                if o.get("participant_id")!=wanted:
                    break
            label,oid=expected[side]
            outcomes.append({"desc":label,"id":oid,"isActive":1,"odds":price})
            found.add(side)
        if found==set(expected) and len(outcomes)==len(m["outcomes"]):
            by_key[group]={"id":mid,"desc":desc,"specifier":spec,"status":0,"banned":False,"outcomes":outcomes,
                           "source_market_updated_at":stamp.isoformat()}
    markets=[x for x in by_key.values() if x is not None]
    if not markets:
        return None
    country,comp=LEAGUES[league]
    eid="dino:"+ident
    raw={"eventId":eid,"_competition":country+" - "+comp,"homeTeamName":h,"awayTeamName":a,
         "estimateStartTime":int(kickoff.timestamp()*1000),"status":"scheduled",
         "sport":{"name":"Football","id":"dino:soccer","category":{"name":country,"id":"dino:"+country.lower(),
                  "tournament":{"name":comp,"id":"dino:"+league}}},
         "markets":markets,"_source":"dino.markets","_book":BOOK,"_source_event_id":ident,
         "_provider_names":names,"_as_of":as_of.isoformat(),"_observed_at":received.isoformat(),
         "_booking_eligible":False,"_market_ids":"internal compatibility labels, not source booking IDs"}
    x=normalize(raw)
    if fixture_history_competition(raw)!=comp or not x["is_prematch"]:
        raise RuntimeError("Engine mapping mismatch")
    rows=odds_rows(eid,markets)
    return x,rows,as_of.isoformat()

def fetch(key, budget, preview=False):
    import requests
    if not key or not 1<=budget<=20:
        raise ValueError("Missing key or invalid credit cap")
    session=requests.Session()
    session.headers.update({"Authorization":"Bearer "+key,"Accept":"application/json"})
    report={"status":"ok","fixtures":0,"odds":0,"credits":0,"leagues_queried":0,"held":0}
    seen={}
    start=now()
    try:
        catalog,left=request(session,"/leagues",{})
        if not isinstance(catalog.get("leagues"),list):
            raise ValueError("Catalogue missing")
        listed={x["league"] for x in catalog["leagues"] if x.get("kind")=="game" and x.get("sport")=="soccer"}
        reserve=50
        cap=min(budget,max(0,left-reserve))
        report["credits_remaining"]=left
        if not cap:
            return [],dict(report,status="cooldown",reason="Credit reserve reached")
        order=[x for x in LEAGUES if x in listed]
        if preview:
            order=["epl"] if "epl" in listed else []
        elif order:
            # Rotate coverage across six-hour collection intervals.
            rotation=(int(start.timestamp())//21600*5)%len(order)
            order=order[rotation:]+order[:rotation]
        local=start.astimezone(WAT)
        end=datetime.combine(local.date()+timedelta(days=2),datetime.min.time(),WAT).astimezone(UTC)
        # Preview uses max 3 credits, automatic jobs at most 20 per invocation.
        for league in order:
            if report["credits"]>=cap or left<=reserve or (now()-start).total_seconds()>48:
                break
            limit=min(cap-report["credits"],left-reserve,3 if not preview else 3)
            body,new_left=request(session,"/odds",{"league":league,"books":BOOK,
                "markets":"total,moneyline_3way","period":"game","alternates":"true",
                "status":"scheduled","start_after":start.isoformat(),"start_before":end.isoformat(),"limit":limit})
            received=now()
            if not isinstance(body.get("events"),list) or len(body["events"])>limit:
                raise ValueError("Invalid response count")
            as_of=parse_ts(body["as_of"])
            if not received-timedelta(minutes=5)<=as_of<=received+timedelta(seconds=30):
                raise ValueError("Stale or future API snapshot")
            spent=left-new_left
            if spent<0 or spent>limit:
                raise ValueError("Unexpected credit change; stop collection")
            report["credits"]+=spent
            left=new_left
            report["credits_remaining"]=left
            report["leagues_queried"]+=1
            for e in body["events"]:
                try:
                    row=adapt(e,league,as_of,received)
                except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
                    row=None
                if not row:
                    report["held"]+=1
                    continue
                x,odds,_=row
                if x["event_id"] in seen:
                    raise ValueError("Duplicate source event")
                seen[x["event_id"]]=row
        rows=list(seen.values())
        report.update(fixtures=len(rows),odds=sum(len(x[1]) for x in rows))
        if not rows:
            report.update(status="cooldown",reason="No qualifying fixtures returned; prior data retained")
        return rows,report
    finally:
        session.close()

def persist(path, records):
    """One SQLite transaction, only fixture/odds tables. No partial write."""
    from src.fixture_identity import fixture_history_competition, canonical_history_team
    from src.team_aliases import resolve_team
    def key(h,a,k,raw):
        l=fixture_history_competition(raw)
        return (l,canonical_history_team(l,resolve_team(h)),canonical_history_team(l,resolve_team(a)),parse_ts(k))
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=rw",uri=True,timeout=10)) as c,c:
        c.execute("BEGIN IMMEDIATE")
        stored={}
        for eid,h,a,k,raw in c.execute("SELECT event_id,home_team,away_team,kickoff_utc,raw_json FROM fixtures WHERE status='not start'"):
            try:
                ident=key(h,a,k,raw)
                if ident[0]:
                    stored.setdefault(ident,[]).append(eid)
            except (ValueError,TypeError,AttributeError):
                continue
        seen=set()
        for x,odds,stamp in records:
            ident=key(x["home"],x["away"],x["kickoff"],x["raw"])
            if not ident[0] or ident[1]==ident[2] or ident in seen:
                raise ValueError("Canonical fixture identity conflict")
            seen.add(ident)
            eid=x["event_id"]
            # Quarantine exact cross-source duplicates, never delete history or predictions.
            for other in stored.get(ident,[]):
                if other!=eid:
                    c.execute("UPDATE fixtures SET status='stale' WHERE event_id=?",(other,))
            c.execute("""INSERT INTO fixtures(event_id,competition,home_team,away_team,kickoff_utc,status,raw_json,updated_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET competition=excluded.competition,
                home_team=excluded.home_team,away_team=excluded.away_team,kickoff_utc=excluded.kickoff_utc,
                status=excluded.status,raw_json=excluded.raw_json,updated_at=excluded.updated_at""",
                (eid,x["competition"],x["home"],x["away"],x["kickoff"],x["status"],x["raw"],stamp))
            c.execute("DELETE FROM odds WHERE event_id=?",(eid,))
            c.executemany("INSERT INTO odds(event_id,market,selection,odds,captured_at) VALUES(?,?,?,?,?)",
                          [(*r,stamp) for r in odds])
        # Do not mark unseen events as missing: capped retrieval is not a complete feed.
        if c.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise ValueError("SQLite integrity failure")

def fixture_child():
    if os.getenv("RENDER","").lower()!="true" or not (ROOT/"data"/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only write")
    try:
        rows,report=fetch(os.getenv("DINO_API_KEY",""),20)
        if rows:
            persist(DB,rows)
    except Exception as e:
        import football_cloud_cycle_v2 as repair
        report={"status":"failed","reason":repair.classify(e)}
    print(PREFIX+json.dumps(report,sort_keys=True),flush=True)

def run_fixture():
    try:
        r=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--fixture-child"],
                         cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                         timeout=85,encoding="utf-8",errors="replace")
        lines=[x[len(PREFIX):] for x in r.stdout.splitlines() if x.startswith(PREFIX)]
        if r.returncode or len(lines)!=1:
            raise RuntimeError("Fixture subprocess failed")
        return json.loads(lines[0])
    except Exception as e:
        import football_cloud_cycle_v2 as repair
        return {"status":"failed","reason":repair.classify(e)}

def serve():
    import football_cloud_jobs_v3 as jobs
    jobs.SCOPE["fixtures"]=(jobs.MAIN,)
    jobs.WRITES["fixtures"]=jobs.MAIN
    original=jobs.run_child
    jobs.run_child=lambda job:run_fixture() if job=="fixtures" else original(job)
    print("Dino fixture job enabled; existing results and grading unchanged.",flush=True)
    jobs.serve()

def install_workflow():
    import football_cloud_jobs_v3 as jobs
    p=ROOT/".github"/"workflows"/"football-auto-refresh.yml"
    old=jobs.WORKFLOW
    new=old.replace("run_job grade-v3 || failed=1","run_job fixtures || failed=1\n            run_job grade-v3 || failed=1")
    new=new.replace('          echo "Fixture collection paused: provider did not return usable JSON."\n',"")
    new=new.replace("timeout-minutes: 14","timeout-minutes: 18")
    if p.exists() and p.read_text(encoding="utf-8")==new:
        print("Workflow already installed.");return
    if not p.exists() or p.read_text(encoding="utf-8")!=old:
        raise RuntimeError("Workflow differs from v3; no overwrite. Send existing YAML.")
    backup=p.with_name(p.name+".dino-backup")
    if backup.exists() and backup.read_text(encoding="utf-8")!=old:
        raise RuntimeError("Backup conflict")
    backup.write_text(old,encoding="utf-8")
    p.write_text(new,encoding="utf-8")
    print("Workflow updated: "+str(p.relative_to(ROOT)))

def preview():
    key=os.getenv("DINO_API_KEY") or getpass.getpass("Dino API key (hidden): ")
    rows,report=fetch(key.strip(),3,True)
    print(json.dumps(report,indent=2))
    for x,odds,stamp in rows:
        print(x["home"],"vs",x["away"],"|",x["kickoff"],"|",[(r[2],r[3]) for r in odds])
    print("Read only: no database or source files changed.")

def selftest():
    from src.db import SCHEMA,_migrate
    from src.fixture_identity import fixture_history_competition
    import tempfile
    t=now().replace(microsecond=0)
    e={"id":"a"*32,"kind":"game","sport":"soccer","league":"epl","status":"scheduled","live":False,
       "start_time":(t+timedelta(hours=5)).isoformat(),"home":{"name":"Aston Villa","id":"a"},
       "away":{"name":"Brighton and Hove Albion","id":"b"},"books":[{"key":BOOK,"markets":[
           {"key":"total","line":"1.5","period":"game","paused":False,"updated_at":t.isoformat(),
            "outcomes":[{"side":"over","point":"1.5","price":"1.25"},{"side":"under","point":"1.5","price":"4.1"}]},
           {"key":"moneyline_3way","line":None,"period":"game","paused":False,"updated_at":t.isoformat(),
            "outcomes":[{"side":"home","price":"2.24","participant_id":"a"},{"side":"draw","price":"3.57","participant_id":None},
                        {"side":"away","price":"3.40","participant_id":"b"}]}]}]}
    for league,(_,name) in LEAGUES.items():
        mapped=adapt(dict(e,league=league),league,t,t)
        assert fixture_history_competition(mapped[0]["raw"])==name
    x,odds,stamp=adapt(e,"epl",t,t)
    assert len(odds)==5 and fixture_history_competition(x["raw"])=="Premier League"
    assert x["event_id"].startswith("dino:") and json.loads(x["raw"])["_booking_eligible"] is False
    import paper_dashboard_v4_repaired as dash
    assert dash.raw_prices(json.loads(x["raw"]),"over15")=={"Over 1.5":1.25,"Under 1.5":4.1}
    with tempfile.TemporaryDirectory() as td:
        p=Path(td)/"test.db"
        with closing(sqlite3.connect(p)) as c,c:
            c.executescript(SCHEMA);_migrate(c)
            c.execute("INSERT INTO team_matches(event_id) VALUES('protected')")
        persist(p,[(x,odds,stamp)])
        persist(p,[(x,odds,stamp)])
        with closing(sqlite3.connect(p)) as c:
            assert c.execute("SELECT COUNT(*) FROM fixtures").fetchone()==(1,)
            assert c.execute("SELECT COUNT(*) FROM odds").fetchone()==(5,)
            assert c.execute("SELECT COUNT(*) FROM team_matches").fetchone()==(1,)
        e["books"][0]["markets"][0]["paused"]=True
        assert len(adapt(e,"epl",t,t)[1])==3
        e["books"][0]["key"]="other"
        assert adapt(e,"epl",t,t) is None
    print("PASS: exact 19-league mapping bridge, market integrity, source ID isolation, idempotent SQLite import, history retained.")
    print("Live API/Render/Neon not tested here.")

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    for flag in ("self-test","preview","serve","fixture-child","install-workflow"):
        g.add_argument("--"+flag,action="store_true")
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.preview:preview()
    elif a.serve:serve()
    elif a.install_workflow:install_workflow()
    else:fixture_child()
