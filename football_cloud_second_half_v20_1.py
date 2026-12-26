"""V20.1: diagnose exact provider second-half market coverage.

Read-only telemetry added to the existing V20 collection. No extra requests,
quota change, database schema change, new model, or relaxed price/identity gate.
Reuses the installed V20 verified historical pack and all prior modules.
"""
from __future__ import annotations
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import football_cloud_second_half_v20 as v20

dino=v20.dino
v14=v20.v14
v16=v20.v16
v18=v20.v18
v19=v20.v19
ROOT=Path(__file__).resolve().parent
EXTRACT=v20.extract_h2

def label(value):
    """Bounded, non-identifying provider market field, never raw payload."""
    if value is None:return "(missing)"
    if type(value) not in (str,int,float):return "(other type)"
    val=str(value)
    return val if len(val)<=48 and all(c.isascii() and (c.isalnum() or c in "_.+- /") for c in val) else "(other)"

def point_label(value):
    try:
        x=Decimal(str(value))
        if x.is_finite() and abs(x)<=1000:
            return str(x.normalize()) if x==0 or x.adjusted()<1 else format(x.normalize(),"f")
    except (ValueError,TypeError,InvalidOperation):pass
    return label(value)

def inspect(event,as_of,received,stats):
    """Explain V20's original extraction outcome without altering acceptance."""
    stats["fixtures_examined"]+=1
    try:
        books=[b for b in event["books"] if b.get("key")==dino.BOOK]
        if len(books)!=1:return "missing or ambiguous SportyBet NG book"
        h2=[m for m in books[0]["markets"] if m.get("period")=="h2"]
        if h2:stats["fixtures_with_h2"]+=1
        for m in h2:
            kind=label(m.get("key"));line=point_label(m.get("line"))
            stats["market_lines"][kind+" @ "+line]+=1
            if kind=="total":
                outcomes=m.get("outcomes")
                if not isinstance(outcomes,list):
                    stats["total_shapes"][line+" | malformed outcomes"]+=1
                    continue
                sides=[]
                for o in outcomes[:12]:
                    if not isinstance(o,dict):sides.append("malformed");continue
                    sides.append(label(o.get("side"))+"="+point_label(o.get("point")))
                stats["total_shapes"][line+" | "+", ".join(sorted(sides))]+=1
        if not h2:return "no second-half market"
        totals=[m for m in h2 if m.get("key")=="total"]
        if not totals:return "no second-half total market"
        exact=[]
        for m in totals:
            try:
                if Decimal(str(m.get("line")))==Decimal(".5"):exact.append(m)
            except (ValueError,TypeError,InvalidOperation):pass
        if not exact:return "no second-half total 0.5 line"
        stats["fixtures_with_exact_line"]+=1
        if len(exact)!=1:return "duplicate exact 0.5 market entries"
        m=exact[0]
        if m.get("paused") is not False:return "paused or missing active flag"
        try:changed=dino.parse_ts(m["updated_at"])
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            return "invalid or missing market timestamp"
        if changed>as_of+timedelta(seconds=30) or changed>received+timedelta(seconds=30):
            return "future market timestamp"
        outcomes=m.get("outcomes")
        if not isinstance(outcomes,list):return "malformed outcomes list"
        seen=set()
        for o in outcomes:
            if not isinstance(o,dict):return "malformed outcome"
            side=o.get("side")
            if side not in ("over","under"):return "unexpected outcome side"
            if side in seen:return "duplicate outcome side"
            seen.add(side)
            try:
                if Decimal(str(o.get("point")))!=Decimal(".5"):return "outcome point differs from 0.5"
            except (ValueError,TypeError,InvalidOperation):return "missing or invalid outcome point"
            if o.get("participant_id") is not None:return "participant-specific total"
            try:v20.price_decimal(o.get("price"))
            except (ValueError,TypeError,InvalidOperation,OverflowError):return "invalid decimal price"
        if seen!={"over","under"}:return "incomplete over/under pair"
        return "passes structural checks"
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError,InvalidOperation):
        return "malformed second-half source structure"

def new_stats():
    return {"fixtures_examined":0,"fixtures_with_h2":0,"fixtures_with_exact_line":0,
            "market_lines":Counter(),"total_shapes":Counter(),"reasons":Counter()}

def summarized(stats):
    return {k:dict(v.most_common(40)) if isinstance(v,Counter) else v for k,v in stats.items()}

def collect_child(slot):
    stats=new_stats()
    old_extract=v20.extract_h2
    old_fetch=v14.fetch
    def extract(event,as_of,received):
        # V20 is still the authority: never admit a pair solely on diagnostics.
        result=old_extract(event,as_of,received)
        try:
            reason=inspect(event,as_of,received,stats)
            stats["reasons"]["accepted exact pair" if result is not None else
                "held by original source gate" if reason=="passes structural checks" else reason]+=1
        except Exception:
            stats["reasons"]["diagnostic unavailable"]+=1
        return result
    def fetch(*a,**k):
        rows,report=old_fetch(*a,**k)
        report["v20_1"]=True
        report["h2_diagnostics"]=summarized(stats)
        return rows,report
    # V20 and V19 install nested wrappers around these functions. Report
    # telemetry is captured inside the existing durable reservation.
    with patch.object(v20,"extract_h2",extract),patch.object(v14,"fetch",fetch):
        return v20.collect_child(slot)

def launch(slot):
    try:
        p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--fixture-child",slot.isoformat()],
            cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            timeout=110,encoding="utf-8",errors="replace")
        lines=[x[len(v18.PREFIX):] for x in p.stdout.splitlines() if x.startswith(v18.PREFIX)]
        if p.returncode or len(lines)!=1:raise RuntimeError("V20.1 fixture child failed")
        return json.loads(lines[0])
    except Exception as exc:return v20.credit.failure(exc)

def diagnostic_card(latest):
    latest=latest or {}
    r=latest.get("h2_diagnostics")
    if not isinstance(r,dict):
        return '<section class="card"><h2>V20.1 · Second-half provider diagnostics</h2><p>Waiting for the next completed fixture refresh. No additional API requests are needed.</p></section>'
    out='<section class="card"><h2>V20.1 · Second-half provider diagnostics</h2>'
    out+='<p>Last completed refresh: '+escape(str(latest.get("observed_utc","Unknown")))+'. Examined '+str(r.get("fixtures_examined",0))+' verified full-time source fixtures; '+str(r.get("fixtures_with_h2",0))+' with second-half markets; '+str(r.get("fixtures_with_exact_line",0))+' with the exact 0.5 total line; '+str(latest.get("h2_complete",0))+' stored exact pairs.</p>'
    for title,key in (("Second-half market keys and lines","market_lines"),("Second-half total outcome shapes","total_shapes"),("Exact pair acceptance and holds","reasons")):
        out+='<h3>'+title+'</h3><ul>'
        for k,v in (r.get(key) or {}).items():out+='<li>'+escape(str(k))+': '+escape(str(v))+'</li>'
        if not r.get(key):out+='<li>None reported</li>'
        out+='</ul>'
    return out+'<p>Counts reflect this scan only. No price is inferred from a different goal line or period. No probability or freshness gate was relaxed.</p></section>'

def configure_preview():
    v20.configure_preview()
    previous=v16.render
    if getattr(previous,"_v20_1",False):return
    def render(settings,rows=None,report=None,error=None):
        html=previous(settings,rows,report,error)
        html=html.replace("Full-time &amp; second-half real-football research · V20","Full-time &amp; second-half real-football research · V20.1")
        if report is not None:
            html=html.replace("</main>",diagnostic_card(report.get("collection"))+"</main>",1)
        return html
    render._v20_1=True
    v16.render=render

def serve():
    configure_preview()
    v20.launch=launch
    print("V20.1: second-half market line and rejection telemetry enabled; V20 exact price gates and quota retained.",flush=True)
    v20.serve()

def selftest():
    import copy
    t=datetime(2026,12,26,20,tzinfo=timezone.utc)
    key=next(iter(dino.LEAGUES))
    def total(period,line):
        return {"key":"total","period":period,"line":line,"paused":False,"updated_at":t.isoformat(),
          "outcomes":[{"side":"over","point":line,"price":"1.25"},{"side":"under","point":line,"price":"3.70"}]}
    event={"id":"a"*32,"sport":"soccer","kind":"game","league":key,"status":"scheduled","live":False,
           "start_time":(t+timedelta(hours=3)).isoformat(),"home":{"id":"h","name":"Test Club A"},"away":{"id":"a","name":"Test Club B"},
           "books":[{"key":dino.BOOK,"markets":[total("game","0.5"),total("h1","0.5"),total("h2","1.5")]}]}
    stats=new_stats()
    assert inspect(event,t,t,stats)=="no second-half total 0.5 line"
    assert stats["market_lines"]=={"total @ 1.5":1}
    assert EXTRACT(event,t,t) is None
    correct=copy.deepcopy(event)
    correct["books"][0]["markets"].append(total("h2","0.5"))
    assert inspect(correct,t,t,stats)=="passes structural checks"
    assert EXTRACT(correct,t,t) is not None
    for change,expected in (
        ("duplicate","duplicate exact 0.5 market entries"),("paused","paused or missing active flag"),
        ("point","outcome point differs from 0.5"),("missing point","missing or invalid outcome point"),
        ("half","incomplete over/under pair"),("side","unexpected outcome side"),
        ("price","invalid decimal price"),("participant","participant-specific total"),("time","future market timestamp")):
        altered=copy.deepcopy(correct)
        ms=altered["books"][0]["markets"];m=ms[-1]
        if change=="duplicate":ms.append(copy.deepcopy(m))
        elif change=="paused":m["paused"]=True
        elif change=="point":m["outcomes"][0]["point"]="1.5"
        elif change=="missing point":m["outcomes"][0].pop("point")
        elif change=="half":m["outcomes"].pop()
        elif change=="side":m["outcomes"][0]["side"]="home"
        elif change=="price":m["outcomes"][0]["price"]="invalid"
        elif change=="participant":m["outcomes"][0]["participant_id"]="h"
        elif change=="time":m["updated_at"]=(t+timedelta(minutes=3)).isoformat()
        assert inspect(altered,t,t,new_stats())==expected,change
        assert EXTRACT(altered,t,t) is None,change
    # Exercise actual nested V20 wrappers with a synthetic V19 child.
    seen=[]
    def fake_request(session,route,params):
        seen.append(params);return {},100
    def fake_fetch(*a,**k):
        x,odds,stamp=v14.adapt(event,key,t,t)
        assert len(odds)==2
        x2,odds2,stamp2=v14.adapt(correct,key,t,t)
        assert len(odds2)==4
        return [(x,odds,stamp),(x2,odds2,stamp2)],{}
    def fake_child(slot):
        dino.request(None,"/odds",{"period":"game","alternates":"true"})
        return v14.fetch("synthetic",t)
    with patch.object(v14,"fetch",fake_fetch),patch.object(dino,"request",fake_request),patch.object(v19,"collection_child",fake_child):
        rows,report=collect_child(t.isoformat())
    assert seen==[{"period":"all","alternates":"true"}]
    assert report["h2_complete"]==1 and report["h2_diagnostics"]["fixtures_examined"]==2
    assert report["h2_diagnostics"]["reasons"]=={"no second-half total 0.5 line":1,"accepted exact pair":1}
    assert "total @ 1.5" in diagnostic_card(report)
    assert "next completed fixture refresh" in diagnostic_card(None)
    print("PASS: exact line diagnostics, missing/duplicate/paused/mismatched outcomes, original acceptance gates, nested collection wrapper and unchanged request parameters/count.")
    print("Synthetic tests only; live provider format and availability must be observed on the next regular collection.")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    m.add_argument("--self-test",action="store_true")
    m.add_argument("--serve",action="store_true")
    m.add_argument("--fixture-child")
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.serve:serve()
    else:collect_child(a.fixture_child)

if __name__=="__main__":main()
