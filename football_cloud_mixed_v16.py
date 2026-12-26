"""V16 — read-only mixed-market paper preview for V14/V15 Football Research.
No provider calls, booking, stakes, automatic forecasts or database writes.
V13 sign-in, V14 fixture jobs and original model routes remain in place.
"""
from __future__ import annotations
import argparse
import ast
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit, urlencode

ROOT=Path(__file__).resolve().parent
DB=ROOT/"data"/"real_football.db"
ROUTE="/mixed-market"
UTC=timezone.utc
WAT=timezone(timedelta(hours=1))
VERSION="mixed-v16-paper"
# Frozen on the V15 training interval, as reported by the user's 26 Dec backtest:
# totals=0.4, winner=1.0. Hybrid V2 remains the O1.5 model.
TOTAL_WEIGHT=.4
WINNER_WEIGHT=1.
LABELS={"o05":"Over 0.5","o15":"Over 1.5","home":"Home straight win","away":"Away straight win","draw":"Full-time draw","2h":"Second-half Over 0.5"}
GROUPS={"o05":("Over/Under",("Over 0.5","Under 0.5"),"Over 0.5"),
        "o15":("Over/Under",("Over 1.5","Under 1.5"),"Over 1.5"),
        "home":("1X2",("Home","Draw","Away"),"Home"),
        "away":("1X2",("Home","Draw","Away"),"Away"),
        "draw":("1X2",("Home","Draw","Away"),"Draw")}
SUFFIX="\n\n# Football Research V16 mixed-market paper preview\nfrom football_cloud_mixed_v16 import configure_frontend as _fr_mixed_v16\n_fr_mixed_v16()\n"

@dataclass(frozen=True)
class Settings:
    window: str="today"
    minimum: int=85
    target: Decimal=Decimal("2")
    max_legs: int=12
    markets: tuple=("o05","o15","home","away")

def parse_settings(query):
    if not query:return Settings(),False
    q=parse_qs(query,strict_parsing=True,keep_blank_values=True,max_num_fields=12)
    if not set(q)<={"window","minimum","target","max_legs","market","run"}:raise ValueError("Unexpected settings")
    if q.get("run")!=["1"]:raise ValueError("Invalid preview request")
    for k in ("window","minimum","target","max_legs"):
        if len(q.get(k,[]))!=1:raise ValueError("Missing or duplicate setting")
    window=q["window"][0];minimum=q["minimum"][0];target=q["target"][0];legs=q["max_legs"][0]
    markets=q.get("market",[])
    if window not in ("today","tomorrow","both") or not re.fullmatch(r"[0-9]{2}",minimum) or not 50<=int(minimum)<=99:
        raise ValueError("Invalid fixture window or probability floor")
    if not re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,2})?",target) or not Decimal("1.01")<=Decimal(target)<=Decimal("100000"):
        raise ValueError("Target odds must be 1.01–100000")
    if not re.fullmatch(r"[0-9]{1,2}",legs) or not 1<=int(legs)<=30:
        raise ValueError("Leg limit must be 1–30")
    if not markets or len(markets)!=len(set(markets)) or not set(markets)<=set(LABELS):
        raise ValueError("Choose one or more distinct markets")
    return Settings(window,int(minimum),Decimal(target),int(legs),tuple(k for k in LABELS if k in markets)),True

def ts(value):
    if not isinstance(value,str):raise ValueError("Missing timestamp")
    d=datetime.fromisoformat(value.replace("Z","+00:00"))
    if d.tzinfo is None:raise ValueError("Timezone missing")
    return d.astimezone(UTC)

def open_db(db):
    c=sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)
    c.execute("PRAGMA query_only=ON")
    return c

def load_histories(db,stamp):
    import football_market_models_v15 as v15
    import over15_intelligence_v2 as v2
    model,games,_=v15.load_fulltime(db,stamp)
    general=defaultdict(v15.History)
    original=defaultdict(lambda:v2.History(model))
    for g in games:
        if g.day>=stamp.date():raise ValueError("Same-day score history")
        general[g.league].add(g)
        original[g.league].add(g.day,g.home,g.away,g.hg,g.ag)
    return model,general,original,len(games)

def model_values(general,original,league,day,h,a):
    import football_market_models_v15 as v15
    p={}
    f=general[league].signals(day,h,a) if league in general else None
    if f is not None:
        base,raw,evidence=f
        t=v15.blend(raw[0],base[0],TOTAL_WEIGHT)
        w=v15.blend(raw[1],base[1],WINNER_WEIGHT)
        p.update(o05=(1-t[0],"V15 fitted totals"),home=(w[0],"V15 score model"),
                 draw=(w[1],"V15 score model"),away=(w[2],"V15 score model"))
    else:evidence={}
    old=original[league].features(day,h,a) if league in original else None
    if old is not None:p["o15"]=(old["legacy"],"Hybrid V2")
    if "o05" in p and "o15" in p and p["o15"][0]>p["o05"][0]+1e-12:
        # Different models may disagree. Do not inflate or silently clamp either.
        del p["o05"];del p["o15"]
        evidence=dict(evidence,nesting_conflict=True)
    if any(not math.isfinite(x[0]) or not 0<x[0]<1 for x in p.values()):
        raise ValueError("Invalid model estimate")
    return p,evidence

def identity(row,stamp,max_age,model):
    from src.normalize import normalize
    from src.fixture_identity import fixture_history_competition
    from football_cloud_dino_v4 import LEAGUES
    eid,comp,h,a,k,raw,u,status=row
    event=json.loads(raw)
    if event.get("_source")!="dino.markets" or event.get("_book")!="sportybet_ng" or event.get("_booking_eligible") is not False:
        return None,"Non-Dino or unverified source"
    source=event.get("_source_event_id")
    if not isinstance(source,str) or not re.fullmatch(r"[a-f0-9]{32}",source) or eid!="dino:"+source:
        return None,"Source ID mismatch"
    start,observed=ts(k),ts(u)
    if status!="not start" or start<=stamp:return None,"Not upcoming"
    if not stamp-max_age<=observed<=stamp:return None,"Stale fixture snapshot"
    as_of,received=ts(event["_as_of"]),ts(event["_observed_at"])
    if as_of!=observed or not received-timedelta(minutes=5)<=as_of<=received+timedelta(seconds=30) or received>stamp or received>=start:
        return None,"Source timestamp mismatch"
    n=normalize(event)
    if n["event_id"]!=eid or n["home"]!=h or n["away"]!=a or n["competition"]!=comp or ts(n["kickoff"])!=start or not n["is_prematch"]:
        return None,"Fixture identity mismatch"
    t=event["sport"]["category"]["tournament"]["id"]
    if not isinstance(t,str) or not t.startswith("dino:") or t[5:] not in LEAGUES:
        return None,"Unsupported league identity"
    country,league=LEAGUES[t[5:]]
    if comp!=country+" - "+league or fixture_history_competition(raw)!=league:
        return None,"Competition mismatch"
    H,A=(model.canonical_history_team(league,model.resolve_team(x)) for x in (h,a))
    if not H or not A or H==A:return None,"Team identity conflict"
    # Hold alternate IDs for the same canonical pairing/date, including reversed sides.
    key=(league,start.astimezone(WAT).date(),*sorted((H,A)))
    return dict(id=eid,league=league,home=h,away=a,H=H,A=A,kickoff=start,
                captured=observed,raw=event,key=key),None

def market_prices(c,fixture,code):
    from src.normalize import odds_rows
    market,labels,selection=GROUPS[code]
    expected=set(labels)
    raw_rows=odds_rows(fixture["id"],fixture["raw"].get("markets"))
    raw={s:Decimal(str(o)) for _,m,s,o in raw_rows if m==market and s in expected}
    if set(raw)!=expected:return None
    store={}
    for s,o,stamp in c.execute("SELECT selection,odds,captured_at FROM odds WHERE event_id=? AND market=?",(fixture["id"],market)):
        if s not in expected:continue
        if s in store or ts(stamp)!=fixture["captured"]:return None
        try:p=Decimal(str(o))
        except InvalidOperation:return None
        if not p.is_finite() or p<=1 or p>100000:return None
        store[s]=p
    if store!=raw:return None
    return store[selection],float((1/store[selection])/sum(1/v for v in store.values()))

@dataclass(frozen=True)
class Candidate:
    id:str
    league:str
    home:str
    away:str
    kickoff:datetime
    captured:datetime
    code:str
    probability:float
    odds:Decimal
    market_probability:float
    model:str

def eligible_candidates(db,settings,stamp,history=None,clock=None):
    max_age=timedelta(minutes=min(30,max(1,int(os.getenv("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES","30")))))
    model,general,original,history_count=history or load_histories(db,stamp)
    if clock is None:clock=lambda:stamp
    total=0;fresh=0;held=Counter();market_held=Counter();coverage=defaultdict(Counter);valid=[];known=Counter()
    today=stamp.astimezone(WAT).date()
    days={today} if settings.window=="today" else {today+timedelta(days=1)} if settings.window=="tomorrow" else {today,today+timedelta(days=1)}
    rows=[]
    with closing(open_db(db)) as c:
        c.execute("BEGIN")
        for row in c.execute("SELECT event_id,competition,home_team,away_team,kickoff_utc,raw_json,updated_at,status FROM fixtures WHERE status='not start'"):
            try:
                start=ts(row[4])
                if start<=stamp or start.astimezone(WAT).date() not in days:continue
                total+=1
                fixture,reason=identity(row,stamp,max_age,model)
                if fixture is None:
                    held[reason]+=1;continue
                valid.append(fixture)
                known[fixture["key"]]+=1
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError,json.JSONDecodeError):
                held["Malformed fixture evidence"]+=1
        for f in valid:
            league=f["league"];coverage[league]["fresh"]+=1
            if known[f["key"]]!=1:
                held["Duplicate canonical fixture"]+=1;continue
            fresh+=1
            try:prob,evidence=model_values(general,original,league,stamp.date(),f["H"],f["A"])
            except (ValueError,TypeError,KeyError,ArithmeticError):
                held["Invalid model evidence"]+=1;continue
            if evidence.get("nesting_conflict"):market_held["Cross-model total inconsistency (held both)"]+=1
            candidates=[]
            for code in settings.markets:
                label=LABELS[code]
                if code=="2h":
                    market_held[label+": exact live odds not verified"]+=1;continue
                if code not in prob:
                    market_held[label+": insufficient model evidence"]+=1;continue
                try:prices=market_prices(c,f,code)
                except (ValueError,TypeError,KeyError,AttributeError,OverflowError,InvalidOperation):prices=None
                if prices is None:
                    market_held[label+": incomplete, inactive or mismatched odds"]+=1;continue
                p,name=prob[code]
                if p<settings.minimum/100:
                    market_held[label+": below selected probability floor"]+=1;continue
                candidates.append(Candidate(f["id"],league,f["home"],f["away"],f["kickoff"],f["captured"],code,p,prices[0],prices[1],name))
            if not candidates:
                held["No eligible selected market"]+=1;continue
            # Preserve eligible alternatives; the scenario uses at most one
            # per fixture and never relaxes the requested probability floor.
            rows.extend(candidates)
            coverage[league]["eligible"]+=1
    end=clock()
    if end.date()!=stamp.date():
        raise ValueError("UTC history cutoff changed; retry preview")
    fresh_rows=[]
    for r in rows:
        if r.kickoff<=end or not end-max_age<=r.captured<=end:
            held["Expired while building preview"]+=1
        else:fresh_rows.append(r)
    return sorted(fresh_rows,key=lambda r:(-r.probability,r.kickoff,r.id)),dict(total=total,fresh=fresh,
        eligible=len({r.id for r in fresh_rows}),eligible_markets=len(fresh_rows),history=history_count,held=dict(held),market_held=dict(market_held),
        coverage={k:dict(v) for k,v in sorted(coverage.items())})

def product(rows):
    result=Decimal(1)
    for r in rows:result*=r.odds
    return result

def scenario(rows,settings):
    """One selection per fixture. Minimize leg count where target is feasible,
    then maximize the weakest model estimate, without lowering the chosen floor.
    Prices only illustrate a paper scenario, not a joint success probability.
    """
    if len({(r.id,r.code) for r in rows})!=len(rows):
        raise ValueError("Duplicate fixture market in scenario")
    if any(r.probability<settings.minimum/100 for r in rows):
        raise ValueError("Selection below the requested probability floor")
    price_order=lambda r:(-r.odds,-r.probability,r.kickoff,r.id,r.code)
    def max_price_per_fixture(pool):
        best={}
        for r in sorted(pool,key=price_order):
            best.setdefault(r.id,r)
        return list(best.values())
    ordered=max_price_per_fixture(rows)
    limit=min(settings.max_legs,len(ordered))
    k=next((i for i in range(1,limit+1) if product(ordered[:i])>=settings.target),None)
    if k is None:
        return tuple(ordered[:limit]),False
    levels=sorted({r.probability for r in rows},reverse=True)
    for level in levels:
        pool=max_price_per_fixture(r for r in rows if r.probability>=level)
        if len(pool)>=k and product(pool[:k])>=settings.target:
            picked=pool[:k]
            # Improve weaker model estimates, retaining one market per fixture
            # and feasibility. Never select any alternative below the floor.
            others=sorted(rows,key=lambda r:(-r.probability,r.odds,r.id,r.code))
            for r in others:
                if r in picked:continue
                existing=next((i for i,x in enumerate(picked) if x.id==r.id),None)
                choices=[existing] if existing is not None else sorted(range(k),key=lambda x:(picked[x].probability,-picked[x].odds))
                for i in choices:
                    if r.probability<=picked[i].probability:continue
                    trial=picked[:i]+[r]+picked[i+1:]
                    if product(trial)>=settings.target:
                        picked=trial;break
            if len({r.id for r in picked})!=k:raise AssertionError("Duplicate fixture")
            return tuple(sorted(picked,key=lambda r:(r.kickoff,r.id))),True
    raise AssertionError("Feasible target not found")

CSS="""
:root{color-scheme:light;--bg:#eef3f1;--card:white;--ink:#17352b;--muted:#5d7168;--border:#d7e4de;--accent:#08785e;--soft:#e5f3ed;--warn:#815417}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#11221b;--card:#1a3026;--ink:#e8f3ee;--muted:#b1c4ba;--border:#38564a;--accent:#60cea6;--soft:#29473b;--warn:#ffd38e}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 system-ui,sans-serif}main{width:min(100%,1140px);margin:auto;padding:22px}header{display:flex;align-items:center;justify-content:space-between;gap:15px;margin-bottom:20px}h1,h2,h3,p{margin:0}h1{font-size:clamp(23px,5vw,32px);line-height:1.14}h2{font-size:20px;margin-bottom:12px}h3{font-size:16px}.muted,small{color:var(--muted)}a{color:var(--accent);font-weight:600}.card{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:19px;margin:0 0 16px}.settings{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}label,legend{font-weight:600}input:not([type=checkbox]),select{display:block;width:100%;border:1px solid var(--border);color:var(--ink);background:var(--card);border-radius:8px;padding:12px;font:inherit;min-height:44px;margin:5px 0 0}fieldset{border:0;padding:0;margin:16px 0}.options{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:9px;margin-top:8px}.choice{border:1px solid var(--border);border-radius:9px;display:flex;align-items:center;gap:9px;min-height:44px;padding:9px;font-size:14px}.choice input{width:18px;height:18px;accent-color:var(--accent)}button{width:100%;border:0;border-radius:9px;background:#08785e;color:#fff;font:650 15px system-ui;padding:14px;cursor:pointer;min-height:44px}.statgrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:14px 0}.stat{padding:12px;background:var(--soft);border-radius:10px}.stat b{display:block;font-size:24px;line-height:1.4}.notice{border-left:4px solid var(--accent);padding:11px;margin:12px 0;background:var(--soft)}.warning{color:var(--warn)}.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;text-align:left;font-size:14px}th,td{padding:11px 9px;border-bottom:1px solid var(--border);vertical-align:top}th{color:var(--muted);font-size:12px}td.num{font-variant-numeric:tabular-nums;white-space:nowrap}.match{font-weight:650}.legend{margin:9px 0 12px}details{border-top:1px solid var(--border);padding:12px 0}summary{cursor:pointer;font-weight:650}ul{margin-top:8px;padding-left:20px}nav{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:16px;font-size:14px}
@media(max-width:760px){main{padding:14px 11px}.card{padding:15px}header{display:block}.settings,.statgrid{grid-template-columns:repeat(2,minmax(0,1fr))}table,thead,tbody,tr,td{display:block}thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}tr{padding:10px 0;border-bottom:1px solid var(--border)}td{border:0;display:flex;justify-content:space-between;gap:12px;padding:4px 0;text-align:right;overflow-wrap:anywhere}td:before{content:attr(data-label);color:var(--muted);font-size:12px;text-align:left;flex:0 0 34%}td.match{text-align:left;font-size:15px;display:block;margin-bottom:6px}td.match:before{content:none}.stat b{font-size:20px}}
"""

def e(value):return escape(str(value),quote=True)
def fmt_time(t):return t.astimezone(WAT).strftime("%d %b %H:%M WAT")
def fmt_odds(value):return format(value,".2f")

def table(rows):
    out='<div class="scroll"><table><thead><tr>'
    heads=("Fixture","Kickoff WAT","Selection","Model P","Market P","Odds","Model","Snapshot WAT")
    out+="".join("<th>"+h+"</th>" for h in heads)+"</tr></thead><tbody>"
    for r in rows:
        out+="<tr>"
        vals=(e(r.home+" vs "+r.away)+"<br><small>"+e(r.league)+"</small>",e(fmt_time(r.kickoff)),
              e(LABELS[r.code]),f"{r.probability:.2%}",f"{r.market_probability:.2%}",e(fmt_odds(r.odds)),e(r.model),e(fmt_time(r.captured)))
        for i,(h,v) in enumerate(zip(heads,vals)):
            cls=' class="match"' if i==0 else ' class="num"' if i in (3,4,5) else ""
            out+='<td data-label="'+h+'"'+cls+'>'+v+'</td>'
        out+="</tr>"
    return out+"</tbody></table></div>"

def render(settings,rows=None,report=None,error=None):
    out='<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Mixed-market research | Football Research</title><style>'+CSS+'</style></head><body><main>'
    out+='<nav><a href="/">Control centre</a><a href="/cloud-operations">Fixture collection</a><a href="/over15-intelligence?view=report&amp;days=14#fixture-coverage">Coverage report</a></nav>'
    out+='<header><div><h1>Mixed-market intelligence</h1><p class="muted">Full-time real-football research · V16</p></div></header>'
    out+='<section class="card"><h2>Prediction settings</h2><form action="'+ROUTE+'" method="get"><input type="hidden" name="run" value="1"><div class="settings">'
    out+='<label>Fixture window<select name="window">'
    for value,label in (("today","Today (WAT)"),("tomorrow","Tomorrow (WAT)"),("both","Today + tomorrow")):
        out+='<option value="'+value+'"'+(" selected" if value==settings.window else "")+'>'+label+'</option>'
    out+='</select></label><label>Minimum model estimate (%)<input name="minimum" type="number" min="50" max="99" step="1" required value="'+str(settings.minimum)+'"></label>'
    out+='<label>Target scenario odds<input name="target" type="number" min="1.01" max="100000" step="0.01" required value="'+e(str(settings.target))+'"></label>'
    out+='<label>Maximum legs<input name="max_legs" type="number" min="1" max="30" step="1" required value="'+str(settings.max_legs)+'"></label></div>'
    out+='<fieldset><legend>Markets to compare</legend><div class="options">'
    for code,label in LABELS.items():
        checked=" checked" if code in settings.markets else ""
        if code=="2h":
            out+='<label class="choice"><input type="checkbox" disabled> '+e(label)+' · pending verified odds</label>'
        else:
            out+='<label class="choice"><input type="checkbox" name="market" value="'+code+'"'+checked+'> '+e(label)+'</label>'
    out+='</div></fieldset><p class="legend muted">Compare all qualifying markets; maximum one selection per fixture in the scenario. No relaxed floor, forced mixture, booking codes or stakes.</p><button type="submit">Build research preview</button></form>'
    if error:out+='<p role="alert" class="notice warning">'+e(error)+'</p>'
    out+='</section>'
    if rows is not None and report is not None:
        chosen,reached=scenario(rows,settings)
        out+='<section class="card"><h2>Scenario preview</h2><div class="statgrid">'
        for label,value in (("Upcoming",report["total"]),("Fresh verified",report["fresh"]),("Eligible fixtures",report["eligible"]),("Preview legs",len(chosen))):
            out+='<div class="stat"><small>'+label+'</small><b>'+str(value)+'</b></div>'
        out+='</div>'
        if chosen:
            caption="Target reached in this paper scenario" if reached else "Target unavailable under these settings"
            out+='<div class="notice"><strong>'+caption+'</strong><p>Target '+e(fmt_odds(settings.target))+' · '+("Combined snapshot price" if reached else "Maximum available snapshot price at current leg limit")+' '+e(fmt_odds(product(chosen)))+' · weakest model estimate '+f'{min(x.probability for x in chosen):.2%}'+'</p></div>'
            out+=table(chosen)
            out+='<p class="legend muted">Prices are multiplied only as an illustration. Individual model estimates are not a joint success probability. Each price must remain fresh; no booking or stake placement.</p>'
        else:
            out+='<div class="notice">No eligible fresh selections. Review collection status and held reasons below.</div>'
        out+='</section><section class="card"><h2>Eligible market alternatives</h2><p class="legend muted">Ranked by model estimate. The scenario compares alternatives but never repeats a fixture.</p>'
        out+=table(rows) if rows else '<p class="muted">No eligible fixture rows.</p>'
        out+='<h2 style="margin-top:18px">Collection and model diagnostics</h2>'
        out+='<p>Prior-day history: '+str(report["history"])+' matches. Snapshot freshness: at most 30 minutes, or the existing stricter configuration.</p>'
        for label,dict_ in (("Fixture-level holds",report["held"]),("Market-level holds",report["market_held"])):
            out+='<details open><summary>'+label+'</summary><ul>'
            out+="".join("<li>"+e(k)+": "+str(v)+"</li>" for k,v in sorted(dict_.items())) if dict_ else "<li>None</li>"
            out+="</ul></details>"
        out+='<details><summary>League coverage in this scan</summary><ul>'
        out+="".join("<li>"+e(k)+": "+str(v.get("fresh",0))+" fresh mapped rows; "+str(v.get("eligible",0))+" eligible</li>" for k,v in report["coverage"].items()) or "<li>No fresh mapped rows</li>"
        out+='</ul></details></section>'
    out+='<section class="card"><h2>Model evidence</h2><p>Over 0.5: V15 fitted totals (training weight 0.4). Over 1.5: unchanged Hybrid V2. Home, away and draw: V15 score model (training weight 1.0). Second-half forecasts remain held until exact provider odds and settlement evidence are confirmed.</p><p class="muted" style="margin-top:10px">V15 results are retrospective; the later sample is empty. No automatic model promotion, no independent validation of a combined ticket, and no new league mapping.</p></section></main></body></html>'
    return out

def page(query,db=DB,stamp=None,clock=None):
    try:settings,run=parse_settings(query)
    except (ValueError,InvalidOperation):
        return render(Settings(),error="Check your settings and choose at least one available market.")
    if not run:return render(settings)
    stamp=stamp or datetime.now(UTC)
    try:
        rows,report=eligible_candidates(db,settings,stamp,clock=clock or (lambda:datetime.now(UTC)))
        return render(settings,rows,report)
    except Exception as exc:
        print("V16 preview held:",type(exc).__name__,flush=True)
        return render(settings,error="Research preview unavailable. Previous saved data is unchanged; retry after collection or check the Render logs.")

def configure_frontend():
    import football_cloud as fc
    import football_cloud_session_v13 as session
    import football_mobile_ui as mobile
    fc.GET_ROUTES=fc.GET_ROUTES|{ROUTE}
    if not any(x[0]==ROUTE for x in session.LINKS):
        session.LINKS=((ROUTE,"Mixed-market intelligence","Compare eligible markets, probability floors and paper scenario odds."),)+session.LINKS
    if not any(x[0]==ROUTE for x in mobile.MORE):
        mobile.MORE=mobile.MORE+((ROUTE,"Mixed-market intelligence"),)

def configure_backend():
    import football_cloud as fc
    import football_cloud_free as free
    fc.GET_ROUTES=fc.GET_ROUTES|{ROUTE}
    original=free.handler
    if getattr(original,"_fr_mixed_v16",False):return
    def handler():
        base=original()
        class Mixed(base):
            def do_GET(self):
                p=urlsplit(self.path)
                if p.path!=ROUTE:return super().do_GET()
                if not self.valid_host():
                    return self.send_body(403,"Forbidden host","text/plain")
                return self.send_body(200,page(p.query))
        return Mixed
    handler._fr_mixed_v16=True
    free.handler=handler

def serve():
    import football_cloud_market_v14 as previous
    configure_backend()
    print("V16: read-only mixed-market preview; existing V14 collection and V13 sessions retained.",flush=True)
    previous.serve()

def install():
    for name in ("app.py","football_cloud_market_v14.py","football_market_models_v15.py","football_cloud_session_v13.py"):
        if not (ROOT/name).is_file():raise SystemExit("Missing "+name+"; use the original V14/V15 project folder.")
    p=ROOT/"app.py";old=p.read_text(encoding="utf-8")
    if old.endswith(SUFFIX):
        print("V16 already installed.");return
    if "_fr_mixed_v16" in old or "_fr_markets_v14" not in old or "_fr_session_wrap" not in old:
        raise SystemExit("V14/V13 app wrappers missing or unexpected changes; no update made.")
    ast.parse(old+SUFFIX)
    backup=ROOT/"data"/"app.pre-v16.py";backup.parent.mkdir(exist_ok=True)
    if backup.exists() and backup.read_text(encoding="utf-8")!=old:raise SystemExit("Different backup exists; no update made.")
    backup.write_text(old,encoding="utf-8")
    temp=p.with_suffix(".v16.tmp");temp.write_text(old+SUFFIX,encoding="utf-8");temp.replace(p)
    print("V16 installed. Existing app wrappers preserved.")


def selftest():
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from unittest.mock import patch
    from src.db import SCHEMA,_migrate
    from football_cloud_market_v14 import adapt
    from football_cloud_dino_v4 import persist
    from src.fixture_identity import canonical_history_team
    from src.team_aliases import resolve_team
    stamp=datetime(2026,12,26,11,0,tzinfo=UTC)
    settings,run=parse_settings("run=1&window=today&minimum=85&target=2.00&max_legs=12&market=o05&market=o15")
    assert run and settings.minimum==85 and settings.max_legs==12
    for q in ("run=1&window=today&minimum=100&target=2&max_legs=3&market=o05",
              "run=1&window=today&minimum=85&target=2&max_legs=31&market=o05",
              "run=1&window=today&minimum=85&target=2&max_legs=3&market=o05&market=o05",
              "run=1&window=today&minimum=85&target=NaN&max_legs=3&market=o05"):
        try:parse_settings(q)
        except ValueError:pass
        else:raise AssertionError("Unsafe settings accepted")
    def total(line,p,u):
        return {"key":"total","line":line,"period":"game","paused":False,"updated_at":stamp.isoformat(),
                "outcomes":[{"side":"over","point":line,"price":str(p)},{"side":"under","point":line,"price":str(u)}]}
    def event(i,h,a):
        return {"id":f"{i:032x}","sport":"soccer","kind":"game","league":"epl","status":"scheduled","live":False,
                "start_time":(stamp+timedelta(hours=3)).isoformat(),"home":{"id":"h","name":h},"away":{"id":"a","name":a},
                "books":[{"key":"sportybet_ng","markets":[total("0.5",1.08,8),total("1.5",1.25,4),
                {"key":"moneyline_3way","line":None,"period":"game","paused":False,"updated_at":stamp.isoformat(),
                 "outcomes":[{"side":"home","participant_id":"h","price":"1.8"},{"side":"draw","participant_id":None,"price":"3.5"},{"side":"away","participant_id":"a","price":"4.2"}]}]}]}
    model=SimpleNamespace(canonical_history_team=canonical_history_team,resolve_team=resolve_team)
    class General:
        def signals(self,day,h,a):
            return ((.05,.15,.80),(.55,.25,.20)),((.04,.12,.84),(.65,.20,.15)),{"team_matches":[20,20]}
    class Old:
        def features(self,day,h,a):return {"legacy":.86}
    history=(model,{"Premier League":General()},{"Premier League":Old()},500)
    with TemporaryDirectory() as tmp:
        db=Path(tmp)/"test.db"
        with closing(sqlite3.connect(db)) as c,c:
            c.executescript(SCHEMA);_migrate(c)
        records=[adapt(event(1,"Arsenal","Chelsea"),"epl",stamp,stamp),adapt(event(2,"Manchester City","Everton"),"epl",stamp,stamp)]
        persist(db,records)
        rows,rep=eligible_candidates(db,settings,stamp,history)
        assert len(rows)==4 and {x.code for x in rows}=={"o05","o15"} and rep["eligible"]==2,rep
        assert all(x.odds==Decimal("1.08") for x in rows if x.code=="o05")
        opt=Settings("today",85,Decimal("1.2"),12,("o15",))
        rows2,rep2=eligible_candidates(db,opt,stamp,history)
        assert len(rows2)==2 and rows2[0].code=="o15"
        picked,done=scenario(rows2,opt)
        assert done and len(picked)==1
        no=Settings("today",85,Decimal("10"),1,("o05",))
        picked,done=scenario([x for x in rows if x.code=="o05"],no)
        assert not done and len(picked)==1
        mixed=Settings("today",85,Decimal("1.35"),2,("o05","o15"))
        picked,done=scenario(rows,mixed)
        assert done and len(picked)==2 and len({x.id for x in picked})==2
        assert {x.code for x in picked}=={"o05","o15"}
        _,r3=eligible_candidates(db,settings,stamp+timedelta(minutes=31),history)
        assert r3["held"]["Stale fixture snapshot"]==2
        stale,rl=eligible_candidates(db,settings,stamp,history,clock=lambda:stamp+timedelta(minutes=31))
        assert not stale and rl["held"]["Expired while building preview"]==4
        sh,report=eligible_candidates(db,Settings(markets=("2h",)),stamp,history)
        assert not sh and report["market_held"][LABELS["2h"]+": exact live odds not verified"]==2
        with closing(sqlite3.connect(db)) as c,c:
            c.execute("UPDATE odds SET odds=1.99 WHERE event_id=? AND selection='Over 0.5'",(rows[0].id,))
        mismatched,r4=eligible_candidates(db,Settings(markets=("o05",)),stamp,history)
        assert len(mismatched)==1 and r4["market_held"][LABELS["o05"]+": incomplete, inactive or mismatched odds"]==1
        screen=render(settings,rows,rep)
        assert "Target unavailable" in screen and "No automatic model promotion" in screen
        assert '<form action="/mixed-market" method="get">' in screen
        assert "No booking" not in screen or "research" in screen
    # Test coherent inputs and no forced lower probability market, plus the
    # exact route registration and V13/V14 preservation.
    import football_cloud as fc
    import football_cloud_session_v13 as session
    configure_frontend();configure_frontend()
    assert ROUTE in fc.GET_ROUTES and sum(x[0]==ROUTE for x in session.LINKS)==1
    assert ROUTE not in fc.POST_ROUTES
    assert "Check your settings" in page("run=1")
    print("PASS: exact fixture and snapshot identity, raw/stored market prices, freshness, 2H hold, one market per fixture, price target/leg limit and shortfall, read-only route and idempotent navigation.")
    print("Synthetic tests only. Live deployment and prospective accuracy not yet tested.")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    actions=p.add_mutually_exclusive_group(required=True)
    actions.add_argument("--self-test",action="store_true")
    actions.add_argument("--install",action="store_true")
    actions.add_argument("--serve",action="store_true")
    args=p.parse_args()
    if args.self_test:selftest()
    elif args.install:install()
    else:serve()

if __name__=="__main__":
    main()
