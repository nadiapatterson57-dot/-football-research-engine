"""V14 full-time market collection and quota-safe supplemental refresh.
Existing V13 authentication, V9 jobs, V7 pacing and V3/V4 models retained.
No betting, market promotion, or second-half assumptions.
"""
from __future__ import annotations
import argparse
import ast
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from unittest.mock import patch

ROOT=Path(__file__).resolve().parent
DB=ROOT/"data"/"real_football.db"
UTC=timezone.utc
TABLE="dino_supplement_v14"
PREFIX="DINO_MARKET_V14:"
JOB="fixtures-manual"
SUFFIX="\n\n# Football Research V14 collection controls\nfrom football_cloud_market_v14 import configure_controls as _fr_markets_v14\n_fr_markets_v14()\n"
# Only the confirmed full-time source schema is adapted. This copies the V4
# identity and outcome validation, adding the observed exact 0.5 line.
import football_cloud_dino_v4 as dino
import football_cloud_credit_v7 as credit
BOOK=dino.BOOK
LEAGUES=dino.LEAGUES
ALIASES=dino.ALIASES
parse_ts=dino.parse_ts
BASE_FETCH=credit.fetch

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
        elif key=="total" and str(m.get("line")) in ("0.5","1.5","2.5"):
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

def fetch(key, stamp, cap=None):
    """Instrument the original V7 scan; preserve exact filters and reserve."""
    original_request=dino.request
    original_budget=credit.budget_for
    stats=defaultdict(Counter)
    catalogue=set()
    periods=Counter()
    def request(session, route, params):
        body,left=original_request(session,route,params)
        if route=="/leagues":
            catalogue.update(x["league"] for x in body.get("leagues",[])
                if isinstance(x,dict) and x.get("sport")=="soccer" and x.get("kind")=="game" and isinstance(x.get("league"),str))
        elif route=="/odds":
            league=params["league"]
            stats[league]["pages"]+=1
            events=body.get("events",[])
            if isinstance(events,list):
                stats[league]["returned"]+=len(events)
                for ev in events:
                    if not isinstance(ev,dict): continue
                    for book in ev.get("books",[]):
                        if not isinstance(book,dict) or book.get("key")!=BOOK: continue
                        for m in book.get("markets",[]):
                            if isinstance(m,dict):
                                period=m.get("period")
                                if isinstance(period,str) and len(period)<40:
                                    periods[period]+=1
        return body,left
    def budget(t,left):
        b,n,r=original_budget(t,left)
        return (min(b,cap) if cap is not None else b),n,r
    with patch.object(dino,"request",request),patch.object(dino,"adapt",adapt),patch.object(credit,"budget_for",budget):
        rows,report=BASE_FETCH(key,stamp)
    totals=Counter()
    for x,odds,_ in rows:
        raw=json.loads(x["raw"])
        league=raw["sport"]["category"]["tournament"]["id"].removeprefix("dino:")
        labels={o[2] for o in odds}
        stats[league]["usable"]+=1
        for name,needed in {
            "over05_complete":{"Over 0.5","Under 0.5"},
            "over15_complete":{"Over 1.5","Under 1.5"},
            "win3_complete":{"Home","Draw","Away"},
        }.items():
            if needed<=labels:
                totals[name]+=1
                stats[league][name]+=1
    report.update({k:totals[k] for k in ("over05_complete","over15_complete","win3_complete")})
    report.update(v14=True,observed_utc=dino.now().isoformat(),
                  catalogue_leagues=len(catalogue),unsupported_catalogue_count=len(catalogue-set(LEAGUES)),
                  league_coverage={l:dict(stats[l],catalogued=l in catalogue) for l in LEAGUES},
                  historical_candidate_catalogue={k:k in catalogue for k in ("poland_ekstraklasa","usa_mls")},
                  market_periods=dict(periods),second_half="Held: exact provider period and settlement evidence not verified")
    return rows,report


def scheduled(key, stamp, db):
    # V7 maintains the original schedule and original audited slot semantics.
    with patch.object(credit,"fetch",fetch):
        return credit.collect(key,stamp,db)


def open_db(db, mode="ro"):
    return sqlite3.connect(db.resolve().as_uri()+"?mode="+mode,uri=True,timeout=10)


def existing_manual(db,slot):
    with closing(open_db(db)) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone():
            return None
        row=c.execute("SELECT report FROM "+TABLE+" WHERE slot=?",(slot.isoformat(),)).fetchone()
        return json.loads(row[0]) if row else None


def save_manual(db,slot,report,create=False):
    with closing(open_db(db,"rw")) as c,c:
        c.execute("CREATE TABLE IF NOT EXISTS "+TABLE+" (slot TEXT PRIMARY KEY, report TEXT NOT NULL)")
        if create:
            c.execute("INSERT INTO "+TABLE+" VALUES(?,?)",(slot.isoformat(),json.dumps(report,sort_keys=True)))
        elif c.execute("UPDATE "+TABLE+" SET report=? WHERE slot=?",(json.dumps(report,sort_keys=True),slot.isoformat())).rowcount!=1:
            raise RuntimeError("Supplementary reservation missing")


def manual_plan(db,stamp):
    slot=credit.slot_for(stamp)
    result=dict(status="cooldown",credits=0,fixtures=0,slot=slot.isoformat(),next_refresh_utc=(slot+credit.STEP).isoformat())
    old=credit.prior(db,slot)
    if not old:
        return dict(result,reason="Run scheduled fixture collection first.")
    if existing_manual(db,slot):
        return dict(result,reason="One supplemental attempt already reserved in this slot. No new credits requested.")
    with closing(open_db(db)) as c:
        observed=c.execute("SELECT observed FROM "+credit.TABLE+" WHERE slot=?",(slot.isoformat(),)).fetchone()
    if not observed or stamp<parse_ts(observed[0])+timedelta(minutes=30):
        return dict(result,reason="Wait 30 minutes after the scheduled collection before a supplemental refresh.")
    if old.get("status") not in ("ok","cooldown") or any(type(old.get(k)) is not int for k in ("budget","credits","credits_remaining")):
        return dict(result,reason="Previous credit usage not confirmed; no supplemental refresh.")
    if not 0<=old["credits"]<=old["budget"]<=credit.CAP:
        return dict(result,reason="Invalid prior credit allocation.")
    cap=min(10,old["budget"]-old["credits"],max(0,old["credits_remaining"]-credit.RESERVE))
    if not cap:
        return dict(result,reason="No unused credits in this slot; wait for the next scheduled collection.")
    return dict(result,status="reserved",reserved_credits=cap,reserved_utc=stamp.isoformat(),
                reason="One supplemental attempt reserved; actual usage is not yet known", credits=None)


def manual_child(key,stamp,db):
    slot=credit.slot_for(stamp)
    reservation=existing_manual(db,slot)
    if not reservation or reservation.get("status")!="reserved":
        return {"status":"cooldown","reason":"No valid reservation for this slot","credits":0,"fixtures":0}
    if stamp-parse_ts(reservation["reserved_utc"])>timedelta(minutes=3):
        return {"status":"cooldown","reason":"Reservation expired; no automatic retry","credits":0,"fixtures":0}
    cap=reservation["reserved_credits"]
    if type(cap) is not int or not 1<=cap<=10:
        raise ValueError("Invalid reservation")
    # Errors are intentionally not retried. Durable reservation stays in Neon.
    rows,report=fetch(key,stamp,cap)
    if rows:
        dino.persist(db,rows)
    report.update(reserved_credits=cap,supplemental=True)
    save_manual(db,slot,report)
    return report


def child(mode):
    if os.getenv("RENDER","").lower()!="true" or not (ROOT/"data"/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only write")
    try:
        key=os.getenv("DINO_API_KEY","")
        if not key: raise ValueError("Missing provider configuration")
        report=(manual_child if mode=="manual" else scheduled)(key,dino.now(),DB)
    except Exception as exc:
        report=credit.failure(exc)
    print(PREFIX+json.dumps(report,sort_keys=True),flush=True)


def run_fixture(mode="scheduled"):
    try:
        p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--fixture-child",mode],
                         cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                         timeout=85,encoding="utf-8",errors="replace")
        lines=[x[len(PREFIX):] for x in p.stdout.splitlines() if x.startswith(PREFIX)]
        if p.returncode or len(lines)!=1:
            raise RuntimeError("Fixture subprocess failed")
        return json.loads(lines[0])
    except Exception as exc:
        return credit.failure(exc)


def execute_manual():
    """Reserve first, durably, before provider requests. The existing job lock
    serializes local work; the Neon advisory transaction serializes persistence.
    A timeout/crash cannot cause repeated charges from this manual route.
    """
    import football_cloud_free as free
    import football_cloud_jobs_v3 as jobs
    if not os.getenv("DINO_API_KEY",""):
        raise RuntimeError("Provider configuration missing")
    with free.transaction() as pg:
        remote=free.inventory(pg)
        jobs.hydrate_scope(pg,remote,JOB)
        stamp=dino.now()
        report=manual_plan(DB,stamp)
        changed=0
        if report["status"]=="reserved":
            save_manual(DB,credit.slot_for(stamp),report,create=True)
            changed=jobs.persist_scope(pg,remote,JOB)
    # First transaction must have committed, including reservation.
    if report["status"]=="reserved":
        with free.transaction() as pg:
            remote=free.inventory(pg)
            jobs.hydrate_scope(pg,remote,JOB)
            if credit.slot_for(dino.now())!=credit.slot_for(stamp):
                report={"status":"cooldown","reason":"Slot ended after reservation; no provider request","credits":0,"fixtures":0}
            else:
                report=run_fixture("manual")
                if report.get("status") not in ("ok","cooldown"):
                    raise RuntimeError("Supplement not confirmed; durable reservation retained, no retry in this slot")
                changed+=jobs.persist_scope(pg,remote,JOB)
    result="Cloud job committed to Neon: "+JOB+" | "+json.dumps({**report,"updated_files":int(changed>0)},sort_keys=True)
    print(result,flush=True)
    return result


def latest_report(db):
    reports=[]
    with closing(open_db(db)) as c:
        for table in (credit.TABLE,TABLE):
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
                row=c.execute("SELECT report FROM "+table+" ORDER BY slot DESC LIMIT 1").fetchone()
                if row:
                    r=json.loads(row[0])
                    if r.get("v14"):
                        reports.append(r)
    return max(reports,key=lambda r:r["observed_utc"]) if reports else None


def market_panel(db,stamp):
    """Current snapshot coverage, not prediction accuracy."""
    r=latest_report(db)
    out='<section class="panel" id="fixture-coverage"><h2>V14 · Fixture and market coverage</h2>'
    out+='<p>Full-time markets: Over 0.5, Over 1.5, Over 2.5 and 1X2. Second-half Over 0.5 is held pending exact source and score evidence.</p>'
    if r is None:
        return out+'<p>No V14 fixture collection has completed yet.</p></section>'
    out+='<p>Last scan: '+escape(r["observed_utc"])+' · '+str(r["catalogue_leagues"])+' real-football league keys listed by provider; '+str(r["unsupported_catalogue_count"])+' outside approved history mapping. Not all listed leagues have upcoming fixtures.</p>'
    candidates=r.get("historical_candidate_catalogue",{})
    if candidates:
        out+='<p>V8 historical candidates (not approved for modelling): '+"; ".join(escape(k)+(": listed" if v else ": not listed") for k,v in candidates.items())+". Catalogue listing does not establish priced-fixture availability.</p>"
    out+='<div style="overflow-x:auto"><table><thead><tr><th>League</th><th>Scan status</th><th>Returned</th><th>Usable</th><th>O0.5 pairs</th><th>O1.5 pairs</th><th>1X2 sets</th></tr></thead><tbody>'
    for l,(country,name) in LEAGUES.items():
        x=r["league_coverage"].get(l,{})
        status=("Not in catalogue" if not x.get("catalogued") else "Not scanned" if not x.get("pages") else "No fixtures returned" if not x.get("returned") else "Held by identity/market gates" if not x.get("usable") else "Usable source rows")
        out+="<tr><td>"+escape(country+" · "+name)+"</td><td>"+status+"</td>"+''.join("<td>"+str(int(x.get(k,0)))+"</td>" for k in ("returned","usable","over05_complete","over15_complete","win3_complete"))+"</tr>"
    out+="</tbody></table></div>"
    counts=Counter()
    with closing(open_db(db)) as c:
        for eid,kick,updated,raw in c.execute("SELECT event_id,kickoff_utc,updated_at,raw_json FROM fixtures WHERE status='not start' AND event_id LIKE 'dino:%'"):
            try:
                if parse_ts(kick)<=stamp: continue
                obj=json.loads(raw)
                if obj.get("_source")!="dino.markets" or obj.get("_book")!=BOOK: continue
                age=stamp-parse_ts(updated)
                if timedelta(0)<=age<=timedelta(minutes=30):
                    counts["fresh"]+=1
                else:
                    counts["stale"]+=1
            except (TypeError,ValueError,AttributeError,KeyError):
                counts["invalid"]+=1
    out+='<p><strong>Upcoming saved Dino fixtures:</strong> '+str(counts["fresh"])+' fresh (30-minute snapshot window), '+str(counts["stale"])+' stale, '+str(counts["invalid"])+' invalid. Fresh counts are not model eligibility. Existing forecasts still require sufficient verified history.</p>'
    return out+'</section>'


def configure_controls():
    import football_cloud_controls_v12 as controls
    if JOB in controls.JOBS: return
    controls.JOBS["fixtures"]=("Scheduled fixture collection","Today and tomorrow; verified full-time markets, existing six-hour quota.")
    controls.JOBS[JOB]=("Supplemental fresh fixtures","At most once per slot, 30 minutes after scheduled scan, only unused allocation (maximum 10 credits).")
    panel=controls.panel
    summary=controls.summary
    def new_panel(*args,**kwargs):
        return panel(*args,**kwargs).replace("one collection per six-hour slot; the existing provider-credit limit stays active.","scheduled collection per six-hour slot plus one optional supplemental request within unused slot credits.").replace("</section>",'<p><a href="/over15-intelligence?view=report&amp;days=14#fixture-coverage">Fixture and market coverage report</a></p></section>',1)
    def new_summary(job,report,error=None):
        html=summary(job,report,error)
        if not error and isinstance(report,dict) and job in ("fixtures",JOB):
            extra=""
            for k,label in (("over05_complete","Complete full-time O/U 0.5 pairs"),("win3_complete","Complete 1X2 sets"),("catalogue_leagues","Provider real-football league keys"),("unsupported_catalogue_count","League keys outside approved history"),("reserved_credits","Supplemental reserved credits")):
                if type(report.get(k)) is int:
                    extra+="<p>"+label+": <strong>"+str(report[k])+"</strong></p>"
            extra+='<p><a href="/over15-intelligence?view=report&amp;days=14#fixture-coverage">Review fixture coverage</a></p>'
            html=html.replace("</section>",extra+"</section>",1)
        return html
    controls.panel=new_panel
    controls.summary=new_summary


def serve():
    import football_cloud_jobs_v3 as jobs
    import football_cloud_history_v9 as history
    import football_cloud_session_v13 as session
    jobs.SCOPE[JOB]=(jobs.MAIN,)
    jobs.WRITES[JOB]=jobs.MAIN
    original=jobs.execute_job
    jobs.execute_job=lambda job:execute_manual() if job==JOB else original(job)
    credit.run_fixture=run_fixture
    original_panel=history.history_panel
    def combined(db,stamp):
        content=original_panel(db,stamp)
        try:
            return content+market_panel(db,stamp)
        except Exception as exc:
            print("V14 coverage report unavailable:",type(exc).__name__,flush=True)
            return content+'<section><h2>Fixture coverage</h2><p>Report unavailable; existing data retained.</p></section>'
    history.history_panel=combined
    print("V14: verified full-time markets, coverage audit, quota-safe supplemental refresh.",flush=True)
    session.serve()


def install():
    for name in ("app.py","football_cloud_session_v13.py","football_cloud_controls_v12.py"):
        if not (ROOT/name).is_file():
            raise SystemExit("Missing "+name+"; install in the existing V13 project.")
    p=ROOT/"app.py"
    old=p.read_text(encoding="utf-8")
    if old.endswith(SUFFIX):
        print("V14 already installed.")
        return
    if "_fr_markets_v14" in old or "_fr_session_wrap" not in old or "_fr_cloud_controls" not in old:
        raise SystemExit("Unexpected app wrappers; no change made.")
    ast.parse(old+SUFFIX)
    backup=ROOT/"data"/"app.pre-v14.py"
    backup.parent.mkdir(exist_ok=True)
    if backup.exists() and backup.read_text(encoding="utf-8")!=old:
        raise SystemExit("Different backup exists; no change made.")
    backup.write_text(old,encoding="utf-8")
    temp=p.with_suffix(".v14.tmp")
    temp.write_text(old+SUFFIX,encoding="utf-8")
    temp.replace(p)
    print("V14 installed. V13 remembered sessions and V12 controls retained.")


def selftest():
    from tempfile import TemporaryDirectory
    from copy import deepcopy
    from types import SimpleNamespace
    from src.db import SCHEMA,_migrate
    stamp=datetime(2026,12,26,8,0,tzinfo=UTC)
    ko=stamp+timedelta(hours=1)
    def total(line,period="game"):
        return {"key":"total","line":line,"period":period,"paused":False,"updated_at":stamp.isoformat(),"outcomes":[
            {"side":"over","point":line,"price":"1.20"},{"side":"under","point":line,"price":"4.50"}]}
    event={"id":"a"*32,"sport":"soccer","kind":"game","league":"epl","status":"scheduled","live":False,
           "start_time":ko.isoformat(),"home":{"id":"h","name":"Arsenal"},"away":{"id":"a","name":"Chelsea"},
           "books":[{"key":BOOK,"markets":[total("0.5"),total("1.5"),total("2.5"),total("0.5","unverified_second_half"),
             {"key":"moneyline_3way","line":None,"period":"game","paused":False,"updated_at":stamp.isoformat(),
              "outcomes":[{"side":"home","participant_id":"h","price":"1.80"},
                          {"side":"draw","participant_id":None,"price":"3.50"},
                          {"side":"away","participant_id":"a","price":"4.20"}]}]}]}
    row=adapt(event,"epl",stamp,stamp)
    labels={r[2] for r in row[1]}
    assert labels=={"Over 0.5","Under 0.5","Over 1.5","Under 1.5","Over 2.5","Under 2.5","Home","Draw","Away"},labels
    assert json.loads(row[0]["raw"])["_booking_eligible"] is False
    duplicate=deepcopy(event)
    duplicate["books"][0]["markets"].append(total("0.5"))
    assert "Over 0.5" not in {r[2] for r in adapt(duplicate,"epl",stamp,stamp)[1]}
    for field,value in (("paused",True),("updated_at",(stamp+timedelta(minutes=2)).isoformat())):
        malformed=deepcopy(event)
        malformed["books"][0]["markets"][0][field]=value
        assert "Over 0.5" not in {r[2] for r in adapt(malformed,"epl",stamp,stamp)[1]}
    wrong=deepcopy(event)
    wrong["books"][0]["markets"][0]["outcomes"][0]["point"]="1.5"
    assert "Over 0.5" not in {r[2] for r in adapt(wrong,"epl",stamp,stamp)[1]}
    wrong=deepcopy(event)
    wrong["league"]="not_epl"
    assert adapt(wrong,"epl",stamp,stamp) is None
    # Simulate full V7 collection with real V14 instrumentation (no network).
    left=2400
    calls=[]
    def request(session,route,params):
        nonlocal left
        calls.append((route,params))
        if route=="/leagues":
            return {"leagues":[{"league":"epl","kind":"game","sport":"soccer"},
                               {"league":"unknown","kind":"game","sport":"soccer"}]},left
        events=[event] if parse_ts(params["start_after"])<=ko<parse_ts(params["start_before"]) else []
        left-=len(events)
        return {"events":events,"as_of":stamp.isoformat(),"next_cursor":None},left
    # Fake only the HTTP transport; all actual parsing, quota and persistence code runs.
    class FakeSession:
        def __init__(self): self.headers={}
        def close(self): pass
    with patch.dict(sys.modules,{"requests":SimpleNamespace(Session=FakeSession)}), TemporaryDirectory() as tmp:
        db=Path(tmp)/"test.db"
        with closing(sqlite3.connect(db)) as c,c:
            c.executescript(SCHEMA)
            _migrate(c)
        with patch.object(dino,"request",request),patch.object(dino,"now",lambda:stamp):
            rep=scheduled("test-only",stamp,db)
            assert rep["over05_complete"]==1 and rep["win3_complete"]==1 and rep["catalogue_leagues"]==2
            assert rep["unsupported_catalogue_count"]==1 and rep["credits"]==1
            assert credit.prior(db,credit.slot_for(stamp))["v14"]
            n=len(calls)
            assert scheduled("test-only",stamp,db)["status"]=="cooldown" and len(calls)==n
        assert "Fixture and market coverage" in market_panel(db,stamp)
        assert manual_plan(db,stamp)["status"]=="cooldown"
        later=stamp+timedelta(minutes=31)
        reservation=manual_plan(db,later)
        assert reservation["status"]=="reserved" and reservation["reserved_credits"]==10,reservation
        save_manual(db,credit.slot_for(stamp),reservation,create=True)
        assert manual_plan(db,later)["status"]=="cooldown"
        with patch.object(dino,"request",request),patch.object(dino,"now",lambda:later):
            # Valid reservation, but provider's old as_of must be held; no repeat.
            try:
                manual_child("test-only",later,db)
            except ValueError:
                pass
            else:
                raise AssertionError("Stale source should fail")
        assert existing_manual(db,credit.slot_for(stamp))["status"]=="reserved"
        assert manual_plan(db,later+timedelta(minutes=1))["status"]=="cooldown"
        # Separate synthetic scenario: successful supplemental run, bounded cap.
        db2=Path(tmp)/"second.db"
        with closing(sqlite3.connect(db2)) as c,c:
            c.executescript(SCHEMA)
            _migrate(c)
        with patch.object(dino,"now",lambda:stamp):
            credit.remember(db2,credit.slot_for(stamp),{
                "status":"ok","budget":12,"credits":10,"credits_remaining":2300})
        reservation2=manual_plan(db2,later)
        assert reservation2["reserved_credits"]==2
        save_manual(db2,credit.slot_for(stamp),reservation2,create=True)
        def fresh_request(session,route,params):
            body,balance=request(session,route,params)
            if route=="/odds":
                body=dict(body,as_of=later.isoformat())
            return body,balance
        with patch.object(dino,"request",fresh_request),patch.object(dino,"now",lambda:later):
            rep2=manual_child("test-only",later,db2)
        assert rep2["status"]=="ok" and rep2["budget"]==2 and rep2["credits"]==1
        assert existing_manual(db2,credit.slot_for(stamp))["status"]=="ok"
        assert manual_plan(db2,later)["status"]=="cooldown"
    # Existing shell and operation whitelist stay unchanged except new action.
    import football_cloud_controls_v12 as controls
    configure_controls()
    html=controls.panel("test-key","test-user")
    assert JOB in controls.JOBS and "Supplemental fresh fixtures" in html and "Fixture and market coverage report" in html
    configure_controls()
    print("PASS: exact FT market pairs, duplicates, paused/stale/mismatched lines, second-half isolation, original V7 quota scan, coverage, manual reservation and retry protection, UI whitelist.")
    print("Live Dino, Render, Neon and second-half markets not tested.")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    modes=p.add_mutually_exclusive_group(required=True)
    modes.add_argument("--self-test",action="store_true")
    modes.add_argument("--install",action="store_true")
    modes.add_argument("--serve",action="store_true")
    modes.add_argument("--fixture-child",choices=("scheduled","manual"))
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.install:install()
    elif a.serve:serve()
    else:child(a.fixture_child)
