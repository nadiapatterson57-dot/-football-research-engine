"""V20: prematch, paper-only Second Half Over 0.5.
Documented Dino period=all / period=h2, key=total, line=0.5.
https://dino.markets/docs/markets/#periods-and-alternate-lines
SportyBet Nigeria second-half market and regulation-time rules:
https://sports.sportybet.com/ng/help?nav=sports
No additional odds calls, no bookmaker booking/settlement claims.
Prepare historical HT/FT evidence locally using the V15 verified join.
The V19 full-time preview and V18 quota/attempt ledger are retained.
"""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from html import escape
from itertools import groupby
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import patch
import football_market_models_v15 as v15
import football_cloud_mixed_v16 as v16
import football_cloud_market_v14 as v14
import football_cloud_dino_v4 as dino
import football_cloud_credit_v7 as credit
import football_cloud_refresh_v18 as v18
import football_cloud_leagues_v19 as v19
import football_league_expansion_v8_2 as v8

ROOT=Path(__file__).resolve().parent
DB=ROOT/"data"/"real_football.db"
PACK=ROOT/"football_second_half_pack_v20.json"
UTC=timezone.utc
VERSION="v20-verified-2h-1"
WEIGHT=.2 # Frozen V15 training weight from the supplied 26 Dec backtest.
MAX_AGE=14
MAX_PACK=12_000_000
MARKET="Second-half Over/Under"
OVER="Second-half Over 0.5"
UNDER="Second-half Under 0.5"
RAW_KEY="_v20_h2_total05"
BASE_LEAGUES={name for _,name in dino.LEAGUES.values()}
_SCREEN_CACHE={}

def digest(obj):
    return sha256(json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()

def retrospective(games):
    """Same V15 history and frozen 0.2 blend, pre-existing test window only."""
    H=defaultdict(v15.History);model=[];base=[];by=defaultdict(lambda:[[],[]])
    total=0
    for day,batch in groupby(games,key=lambda g:g.day):
        batch=list(batch)
        if v15.EVAL_START<=day<v15.LATER:
            for g in batch:
                total+=1
                f=H[g.league].signals(day,g.home,g.away)
                if not f:continue
                b,r,_=f
                p=1-v15.blend(r[0],b[0],WEIGHT)[0];q=1-b[0][0];y=int(g.hg+g.ag>=1)
                model.append((p,y));base.append((q,y))
                by[g.league][0].append((p,y));by[g.league][1].append((q,y))
        for g in batch:H[g.league].add(g)
    a,b=v19.binary_metrics(model),v19.binary_metrics(base)
    passed=bool(a and b and len(model)>=300 and len(model)>=.6*total and a["brier"]<b["brier"] and a["log_loss"]<b["log_loss"])
    return {"passed":passed,"eligible":len(model),"total":total,"model":a,"baseline":b,
            "leagues":{k:{"model":v19.binary_metrics(m),"baseline":v19.binary_metrics(b)} for k,(m,b) in sorted(by.items())},
            "evaluation_start":v15.EVAL_START.isoformat(),"evaluation_end_exclusive":v15.LATER.isoformat(),"weight":WEIGHT}

def prepare(db=DB,data=ROOT/"data",path=PACK,stamp=None):
    stamp=stamp or datetime.now(UTC)
    _,full,_=v15.load_fulltime(db,stamp)
    half,audit,sources=v15.half_history(data,full,stamp.date())
    by={g.key:g for g in full}
    # Exclude all contradictory same-day team appearances, never pick one.
    scoped=[g for g in half if g.league in BASE_LEAGUES]
    teamdays=Counter((g.day,g.league,t) for g in scoped for t in (g.home,g.away))
    games=[g for g in scoped if all(teamdays[g.day,g.league,t]==1 for t in (g.home,g.away))]
    audit["same-day team collisions held"]=len(scoped)-len(games)
    rows=[]
    for g in games:
        f=by[g.key]
        rows.append([g.day.isoformat(),g.league,g.home,g.away,f.hg,f.ag,f.hg-g.hg,f.ag-g.ag])
    if rows:list(check_rows(rows,stamp.date()))
    report=retrospective(games)
    print("Verified HT/FT joined matches:",len(rows),"| source files:",len(sources),"| audit:",audit,flush=True)
    print("Frozen 2H test:",json.dumps({k:v for k,v in report.items() if k!="leagues"},sort_keys=True),flush=True)
    if not rows or not sources or not report["passed"]:
        print("No new pack saved: missing evidence or retrospective screen did not pass. Any existing pack is unchanged; do not deploy a new pack.")
        return None
    doc={"version":VERSION,"paper_only":True,"cutoff":stamp.date().isoformat(),"created_utc":stamp.isoformat(),
         "sources":sources,"rows":rows,"rows_sha256":digest(rows),"retrospective":report}
    doc["pack_sha256"]=digest(doc)
    v8.atomic_json(path,doc)
    print("Saved:",path,"| no database writes or Dino credits.")
    return doc

def check_rows(rows,cutoff):
    if not isinstance(rows,list) or not 1<=len(rows)<=60000:raise ValueError("History size")
    seen=set();teamdays=set();last=None
    for row in rows:
        if not isinstance(row,list) or len(row)!=8:raise ValueError("Malformed row")
        ds,league,h,a,fh,fa,hh,ha=row;d=date.fromisoformat(ds)
        if league not in BASE_LEAGUES or d>=cutoff or d<date(2000,1,1):raise ValueError("League/date mismatch")
        if any(not isinstance(t,str) or not t.strip() or t!=t.strip() for t in (h,a)) or h==a:
            raise ValueError("Invalid team identity")
        if any(type(x) is not int or not 0<=x<=99 for x in (fh,fa,hh,ha)) or hh>fh or ha>fa:
            raise ValueError("HT/FT score contradiction")
        key=(d,league,h,a)
        if key in seen or (last is not None and key<last):raise ValueError("Duplicate or unsorted row")
        for name in (h,a):
            if (d,league,name) in teamdays:raise ValueError("Same-day team collision")
            teamdays.add((d,league,name))
        seen.add(key);last=key
        yield key,fh,fa,hh,ha

def load_history(db,stamp,path=None):
    """Rejoin packed HT scores to the current verified FULL-TIME database.
    Unmatched or altered score identities are never model evidence."""
    path=path or PACK
    empty={"state":"held","rows":0,"matched":0,"reason":"No verified second-half pack installed."}
    if not path.is_file():return {},empty
    try:
        if path.stat().st_size>MAX_PACK:raise ValueError("Oversized pack")
        doc=json.loads(path.read_text(encoding="utf-8"))
        if doc.get("version")!=VERSION or doc.get("paper_only") is not True:raise ValueError("Pack version")
        checksum=doc.pop("pack_sha256")
        if digest(doc)!=checksum:raise ValueError("Pack checksum")
        cutoff=date.fromisoformat(doc["cutoff"])
        if not 0<=(stamp.date()-cutoff).days<=MAX_AGE or v16.ts(doc["created_utc"])>stamp:
            raise ValueError("Expired or future pack")
        sources=doc.get("sources")
        if not isinstance(sources,list) or not sources or any(not isinstance(s,dict) or not re.fullmatch(r"[0-9a-f]{64}",str(s.get("sha256",""))) for s in sources):
            raise ValueError("Missing source evidence")
        if digest(doc["rows"])!=doc["rows_sha256"]:raise ValueError("Row checksum")
        packed=list(check_rows(doc["rows"],cutoff))
        _,full,_=v15.load_fulltime(db,stamp)
        lookup={g.key:(g.hg,g.ag) for g in full}
        games=[];held=0
        for key,fh,fa,hh,ha in packed:
            if lookup.get(key)!=(fh,fa):held+=1;continue
            games.append(v15.Game(*key,fh-hh,fa-ha))
        # Cross-database coverage protects against mismatched/history seed changes.
        if len(games)<.95*len(packed):raise ValueError("Less than 95% exact HT/FT history agreement")
        fingerprint=digest([[g.day.isoformat(),g.league,g.home,g.away,g.hg,g.ag] for g in games])
        if fingerprint not in _SCREEN_CACHE:
            _SCREEN_CACHE.clear();_SCREEN_CACHE[fingerprint]=retrospective(games)
        report=_SCREEN_CACHE[fingerprint]
        info={"state":"ready" if report["passed"] else "held","reason":"Retrospective screen passed; fresh exact odds still required." if report["passed"] else "Frozen blend did not beat prior-day league baseline.",
              "rows":len(packed),"matched":len(games),"unmatched":held,"cutoff":cutoff.isoformat(),"screen":report}
        hist=defaultdict(v15.History)
        if report["passed"]:
            for g in games:hist[g.league].add(g)
        return hist,info
    except Exception as exc:
        print("V20 history held:",type(exc).__name__,flush=True)
        return {},{**empty,"reason":"History pack held: "+(str(exc)[:150] if isinstance(exc,ValueError) else type(exc).__name__)}

def price_decimal(value):
    if isinstance(value,bool):raise ValueError("Invalid price")
    p=Decimal(str(value))
    if not p.is_finite() or not Decimal(1)<p<=Decimal(100000):raise ValueError("Invalid price")
    # Require a lossless decimal representation in the existing REAL odds table.
    if Decimal(str(float(p)))!=p:raise ValueError("Price precision mismatch")
    return p

def extract_h2(event,as_of,received):
    """Only a complete, active exact h2 TOTAL 0.5 pair, never other markets."""
    try:
        if (event["sport"],event["kind"],event["status"],event["live"])!=("soccer","game","scheduled",False):return None
        books=[b for b in event["books"] if b.get("key")==dino.BOOK]
        if len(books)!=1:return None
        markets=[]
        for m in books[0]["markets"]:
            if m.get("key")!="total" or m.get("period")!="h2":continue
            try:line=Decimal(str(m.get("line")))
            except InvalidOperation:continue
            if line==Decimal(".5"):markets.append(m)
        if len(markets)!=1:return None
        m=markets[0]
        if m.get("paused") is not False:return None
        changed=dino.parse_ts(m["updated_at"])
        if changed>as_of+timedelta(seconds=30) or changed>received+timedelta(seconds=30):return None
        vals={}
        for o in m["outcomes"]:
            side=o.get("side")
            if side not in ("over","under") or side in vals or Decimal(str(o.get("point")))!=Decimal(".5") or o.get("participant_id") is not None:
                return None
            vals[side]=str(price_decimal(o["price"]))
        if set(vals)!={"over","under"}:return None
        return {"event_id":event["id"],"book":dino.BOOK,"period":"h2","key":"total","line":"0.5",
                "paused":False,"updated_at":changed.isoformat(),"as_of":as_of.isoformat(),**vals}
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError,InvalidOperation):return None

def adapt_with_h2(original,event,league,as_of,received):
    row=original(event,league,as_of,received)
    if not row:return row # Require valid original full-time source identity.
    x,odds,stamp=row
    p=extract_h2(event,as_of,received)
    if not p:return row
    raw=json.loads(x["raw"])
    raw[RAW_KEY]=p # Separate period evidence, never added to regular markets.
    x=dict(x,raw=json.dumps(raw,ensure_ascii=False,separators=(",",":")))
    return x,[*odds,(x["event_id"],MARKET,OVER,float(Decimal(p["over"]))),
              (x["event_id"],MARKET,UNDER,float(Decimal(p["under"])))],stamp

def collect_child(slot):
    original_request=dino.request;original_adapt=v14.adapt;original_fetch=v14.fetch
    def request(session,route,params):
        # Same V18 pages and credit limits, identical cursor query on every page.
        if route=="/odds" and params.get("period")=="game":
            params=dict(params,period="all")
        return original_request(session,route,params)
    def adapt(e,league,as_of,received):
        return adapt_with_h2(original_adapt,e,league,as_of,received)
    def fetch(*a,**k):
        rows,report=original_fetch(*a,**k)
        report["v20"]=True
        report["second_half"]="Documented h2 total 0.5; exact fresh pairs only; paper research"
        report["h2_complete"]=sum({OVER,UNDER}<={o[2] for o in odds if o[1]==MARKET} for _,odds,_ in rows)
        return rows,report
    with patch.object(dino,"request",request),patch.object(v14,"adapt",adapt),patch.object(v14,"fetch",fetch):
        return v19.collection_child(slot)

def launch(slot):
    try:
        p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--fixture-child",slot.isoformat()],
            cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            timeout=110,encoding="utf-8",errors="replace")
        lines=[x[len(v18.PREFIX):] for x in p.stdout.splitlines() if x.startswith(v18.PREFIX)]
        if p.returncode or len(lines)!=1:raise RuntimeError("V20 fixture child failed")
        return json.loads(lines[0])
    except Exception as exc:return credit.failure(exc)

def exact_prices(c,f):
    raw=f["raw"];p=raw.get(RAW_KEY)
    if not isinstance(p,dict):return None
    if (p.get("event_id"),p.get("book"),p.get("period"),p.get("key"),p.get("line"),p.get("paused"))!=(
        raw.get("_source_event_id"),dino.BOOK,"h2","total","0.5",False):return None
    if v16.ts(p["as_of"])!=f["captured"] or v16.ts(p["updated_at"])>f["captured"]+timedelta(seconds=30):return None
    values={OVER:price_decimal(p["over"]),UNDER:price_decimal(p["under"])}
    stored={}
    for s,o,t in c.execute("SELECT selection,odds,captured_at FROM odds WHERE event_id=? AND market=?",(f["id"],MARKET)):
        if s not in values or s in stored or v16.ts(t)!=f["captured"]:return None
        stored[s]=price_decimal(o)
    if stored!=values:return None
    return values[OVER],float((1/values[OVER])/sum(1/v for v in values.values()))

def second_scan(db,settings,stamp,hist,model):
    """Same verified base identities, one source fixture per canonical date.
    International V19 candidate scores are FT only; never pooled with 2H."""
    max_age=timedelta(minutes=min(30,max(1,int(os.getenv("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30")))))
    today=stamp.astimezone(v16.WAT).date()
    days={today} if settings.window=="today" else {today+timedelta(days=1)} if settings.window=="tomorrow" else {today,today+timedelta(days=1)}
    valid=[];known=Counter();held=Counter();rows=[];pairs=0
    with closing(v16.open_db(db)) as c:
        c.execute("BEGIN")
        for row in c.execute("SELECT event_id,competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE status='not start'"):
            try:
                ko=v16.ts(row[4])
                if ko<=stamp or ko.astimezone(v16.WAT).date() not in days:continue
                f,why=v16.identity(row,stamp,max_age,model)
                if f is None or f["league"] not in BASE_LEAGUES:continue
                valid.append(f);known[f["key"]]+=1
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError):continue
        for f in valid:
            if known[f["key"]]!=1:held["duplicate canonical fixture"]+=1;continue
            try:price=exact_prices(c,f)
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError,InvalidOperation):price=None
            if price is None:held["no exact fresh h2 0.5 pair"]+=1;continue
            pairs+=1
            league=f["league"]
            signal=hist[league].signals(stamp.date(),f["H"],f["A"]) if league in hist else None
            if not signal:held["insufficient verified 2H history"]+=1;continue
            base,raw,_=signal
            p=1-v15.blend(raw[0],base[0],WEIGHT)[0]
            if not math.isfinite(p) or not 0<p<1:held["invalid estimate"]+=1;continue
            if p<settings.minimum/100:held["below selected probability floor"]+=1;continue
            rows.append(v16.Candidate(f["id"],league,f["home"],f["away"],f["kickoff"],f["captured"],"2h",p,price[0],price[1],"V15 frozen 2H blend · V20 paper"))
    return rows,dict(held),pairs

def configure_preview():
    v19.configure_preview()
    previous=v16.eligible_candidates
    if getattr(previous,"_v20",False):return
    def candidates(db,settings,stamp,history=None,clock=None):
        rows,report=previous(db,replace(settings,markets=tuple(k for k in settings.markets if k!="2h")),stamp,history=history,clock=clock)
        if "2h" not in settings.markets:
            report["v20_half"]={"state":"not selected","reason":"Select Second-half Over 0.5 to evaluate verified history and prices."}
            return rows,report
        from src import model
        hist,info=load_history(db,stamp)
        try:
            more,held,pairs=second_scan(db,settings,stamp,hist,model)
        except Exception as exc:
            print("V20 half preview held:",type(exc).__name__,flush=True)
            more,held,pairs=[],{"second-half scan unavailable":1},0
        before={r.id for r in rows}
        new={r.id for r in more}-before
        # Existing scan counted these as having no selected eligible FT market.
        h=report["held"]
        h["No eligible selected market"]=max(0,h.get("No eligible selected market",0)-len(new))
        if not h["No eligible selected market"]:h.pop("No eligible selected market")
        for k,n in held.items():report["market_held"][v16.LABELS["2h"]+": "+k]=n
        end=clock() if clock else stamp
        if end.date()!=stamp.date():raise ValueError("UTC history cutoff changed; retry preview")
        age=timedelta(minutes=min(30,max(1,int(os.getenv("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30")))))
        result=[]
        for r in rows+more:
            if r.kickoff<=end or not end-age<=r.captured<=end:
                h["Expired while building preview"]=h.get("Expired while building preview",0)+1
            else:result.append(r)
        report["eligible"]=len({r.id for r in result})
        report["eligible_markets"]=len(result)
        for league,v in report["coverage"].items():v["eligible"]=len({r.id for r in result if r.league==league})
        report["v20_half"]={**info,"pairs":pairs,"eligible":sum(r.code=="2h" for r in result)}
        return sorted(result,key=lambda r:(-r.probability,r.kickoff,r.id,r.code)),report
    candidates._v19=True;candidates._v17=True;candidates._v20=True
    v16.eligible_candidates=candidates
    previous_render=v16.render
    def render(settings,rows=None,report=None,error=None):
        html=previous_render(settings,rows,report,error)
        html=re.sub(r"Full-time real-football research · V(?:16|17|18|19)", "Full-time &amp; second-half real-football research · V20",html)
        html=html.replace('<label class="choice"><input type="checkbox" disabled> Second-half Over 0.5 · pending verified odds</label>',
            '<label class="choice"><input type="checkbox" name="market" value="2h"'+(" checked" if "2h" in settings.markets else "")+'> Second-half Over 0.5</label>')
        html=html.replace("Second-half forecasts remain held until exact provider odds and settlement evidence are confirmed.",
            "Second-half Over 0.5: V15 frozen 0.2 blend, verified half-time/full-time history, exact fresh h2 prices. Separate paper research; no automatic promotion.")
        if report and "v20_half" in report:
            info=report["v20_half"];latest=report.get("collection") or {}
            card='<section class="card"><h2>V20 · Second-half evidence</h2><p>'+escape(info["reason"])+'</p>'
            card+='<p>Latest collection: '+(str(latest["h2_complete"])+" exact h2 pairs" if "h2_complete" in latest else "No V20 scan reported")+'.</p>'
            if "pairs" in info:
                card+='<p>Verified fresh pairs in window: '+str(info["pairs"])+' · Qualifying forecasts: '+str(info["eligible"])+' · Exact historical matches: '+str(info.get("matched",0))+' / '+str(info.get("rows",0))+'.</p>'
                s=info.get("screen") or {}
                if s.get("model") and s.get("baseline"):
                    card+='<p>Retrospective common sample: '+str(s["eligible"])+' / '+str(s["total"])+'. Frozen blend Brier / log loss: '+f'{s["model"]["brier"]:.6f} / {s["model"]["log_loss"]:.6f}'+'; league baseline: '+f'{s["baseline"]["brier"]:.6f} / {s["baseline"]["log_loss"]:.6f}'+'.</p>'
            card+='<p>Second-half goal means at least one regulation-time goal after half-time. Missing, inactive or mismatched prices and insufficient half-time evidence are held. No half-time evidence is inferred from full-time-only data.</p></section>'
            html=html.replace("</main>",card+"</main>",1)
        return html
    v16.render=render
    old_panel=v14.market_panel
    def panel(db,stamp):
        html=old_panel(db,stamp).replace("Second-half Over 0.5 is held pending exact source and score evidence.",
             "Second-half Over 0.5 uses documented h2 totals; exact pairs only.")
        r=v14.latest_report(db) or {}
        if "h2_complete" in r:html=html.replace("</section>",'<p>Latest collection: '+str(r["h2_complete"])+' complete second-half O/U 0.5 pairs.</p></section>',1)
        return html
    v14.market_panel=panel

def serve():
    configure_preview()
    v19.launch=launch
    print("V20: exact second-half odds in existing quota; verified HT/FT paper previews; existing V19 full-time models retained.",flush=True)
    v19.serve()

def selftest():
    from tempfile import TemporaryDirectory
    import sqlite3,copy
    from src.db import SCHEMA,_migrate
    from src import model
    stamp=datetime(2026,12,26,12,tzinfo=UTC)
    league=next(iter(dino.LEAGUES));country,bucket=dino.LEAGUES[league]
    def total(period,line="0.5",over="1.20",under="4.50"):
        return {"key":"total","period":period,"line":line,"paused":False,"updated_at":stamp.isoformat(),
          "outcomes":[{"side":"over","point":line,"price":over},{"side":"under","point":line,"price":under}]}
    event={"id":"b"*32,"sport":"soccer","kind":"game","league":league,"status":"scheduled","live":False,
          "start_time":(stamp+timedelta(hours=2)).isoformat(),"home":{"id":"h","name":"Test Club A"},"away":{"id":"a","name":"Test Club B"},
          "books":[{"key":dino.BOOK,"markets":[total("game"),total("h1"),total("h2",over="1.30",under="3.60")]}]}
    assert extract_h2(event,stamp,stamp)["over"]=="1.30"
    for change in ("duplicate","paused","wrong point","h1","book","missing"):
        bad=copy.deepcopy(event);ms=bad["books"][0]["markets"]
        if change=="duplicate":ms.append(total("h2"))
        elif change=="paused":ms[-1]["paused"]=True
        elif change=="wrong point":ms[-1]["outcomes"][0]["point"]="1.5"
        elif change=="h1":ms[-1]["period"]="h1"
        elif change=="book":bad["books"][0]["key"]="different"
        else:ms[-1]["outcomes"].pop()
        assert extract_h2(bad,stamp,stamp) is None,change
    row=adapt_with_h2(v14.adapt,event,league,stamp,stamp)
    x,odds,observed=row
    assert len(odds)==4 and len(json.loads(x["raw"])["markets"])==1
    with TemporaryDirectory() as td:
        db=Path(td)/"test.db"
        with closing(sqlite3.connect(db)) as c,c:c.executescript(SCHEMA);_migrate(c)
        dino.persist(db,[row])
        with closing(v16.open_db(db)) as c:
            f,reason=v16.identity(c.execute("SELECT event_id,competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures").fetchone(),stamp, timedelta(minutes=30),model)
            assert f is not None,reason
            assert exact_prices(c,f)[0]==Decimal("1.30")
            assert v16.market_prices(c,f,"o05")[0]==Decimal("1.20")
        class HistoryStub:
            def signals(self,*a):return (((.08,.4,.52),(.4,.3,.3)),((.06,.4,.54),(.4,.3,.3)),{})
        settings=v16.Settings(window="today",minimum=85,markets=("o05","2h"))
        half={bucket:HistoryStub()}
        candidates,held,pairs=second_scan(db,settings,stamp,half,model)
        assert len(candidates)==1 and pairs==1 and candidates[0].code=="2h"
        configure_preview()
        base=(model,defaultdict(v15.History),{},0)
        with patch.object(v19,"load_pack",return_value=({},[],"No V19 pack")),patch(__name__+".load_history",return_value=(half,{"state":"ready","reason":"synthetic","matched":1,"rows":1})):
            rows,report=v16.eligible_candidates(db,settings,stamp,history=base)
            assert report["eligible"]==1 and rows[0].code=="2h",report
            html=v16.render(settings,rows,report)
            assert 'value="2h" checked' in html and "V20 · Second-half evidence" in html
            assert len(v16.scenario(rows,settings)[0])==1
        with closing(sqlite3.connect(db)) as c,c:c.execute("UPDATE odds SET odds=1.31 WHERE selection=?",(OVER,))
        assert not second_scan(db,settings,stamp,half,model)[0]
        dino.persist(db,[adapt_with_h2(v14.adapt,{**event,"books":[{"key":dino.BOOK,"markets":[total("game")]}]},league,stamp,stamp)])
        assert not second_scan(db,settings,stamp,half,model)[0]
    rows=[["2026-12-25",bucket,"A","B",2,1,1,0]]
    assert len(list(check_rows(rows,stamp.date())))==1
    for bad in (rows+rows, [["2026-12-26",bucket,"A","B",2,1,1,0]], [["2026-12-25",bucket,"A","B",2,1,3,0]]):
        try:list(check_rows(bad,stamp.date()))
        except ValueError:pass
        else:raise AssertionError("Invalid history accepted")
    # Simulate a small correctly signed pack; a real unseen-history screen is
    # deliberately not met by one record, and must remain held.
    with TemporaryDirectory() as td:
        pack=Path(td)/"pack.json"
        doc={"version":VERSION,"paper_only":True,"cutoff":stamp.date().isoformat(),"created_utc":stamp.isoformat(),
             "sources":[{"file":"synthetic.csv","sha256":"a"*64}],"rows":rows,"rows_sha256":digest(rows)}
        doc["pack_sha256"]=digest(doc)
        v8.atomic_json(pack,doc)
        g=v15.Game(date(2026,12,25),bucket,"A","B",2,1)
        with patch.object(v15,"load_fulltime",return_value=(model,[g],{})):
            hist,info=load_history(db,stamp,pack)
            assert not hist and info["matched"]==1 and info["state"]=="held",info
        doc["rows"][0][4]=9
        v8.atomic_json(pack,doc)
        assert "checksum" in load_history(db,stamp,pack)[1]["reason"].lower()
    seen=[]
    def fake_request(session,route,params):seen.append(params);return {},100
    def fake_child(slot):
        dino.request(None,"/odds",{"period":"game","cursor":"a"})
        dino.request(None,"/leagues",{})
        assert len(v14.adapt(event,league,stamp,stamp)[1])==4
    with patch.object(dino,"request",fake_request),patch.object(v19,"collection_child",fake_child):
        collect_child(stamp.isoformat())
    assert seen==[{"period":"all","cursor":"a"},{}]
    print("PASS: exact h2 pairs, separate full-time/second-half storage, invalid market holds, price integrity, refresh replacement, mixed preview, history validation and unchanged request count.")
    print("Synthetic tests only. Actual provider availability, local HT/FT screening and live deployment not tested.")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    m.add_argument("--self-test",action="store_true")
    m.add_argument("--prepare",action="store_true")
    m.add_argument("--serve",action="store_true")
    m.add_argument("--fixture-child")
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.prepare:
        if prepare() is None:sys.exit(1)
    elif a.serve:serve()
    else:collect_child(a.fixture_child)

if __name__=="__main__":main()
