"""V19 international expansion for the V18 MIXED-MARKET PAPER preview.

Prepare an auditable pack of public historical scores from the saved V8.2
archive (or download the same public CSVs). Screen EACH market with the
unchanged V16 probabilities on strictly prior-day history. Only historically
screened markets may appear in the V16 paper preview, and only after exact
provider/team/timestamp/price gates. Original V2/V3/V4 routes stay unexpanded.
The extended collector shares V18's existing credit budget and reservation.
"""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager, closing
from datetime import date, datetime, timedelta, timezone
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
import football_league_expansion_v8_2 as v8
import football_market_models_v15 as v15
import over15_intelligence_v2 as v2
import football_cloud_mixed_v16 as v16
import football_cloud_market_v14 as v14
import football_cloud_dino_v4 as dino
import football_cloud_credit_v7 as credit
import football_cloud_refresh_v18 as v18
import football_cloud_coverage_v17 as v17
from src import model, fixture_identity as identities

ROOT=Path(__file__).resolve().parent
PACK=ROOT/"football_league_pack_v19.json"
UTC=timezone.utc
MARKETS=("o05","o15","home","away","draw")
BASELINE_KEYS=tuple(dino.LEAGUES)
MAX_PACK=8_000_000
MAX_PACK_AGE=14
VERSION="v19-market-screen-1"

def digest(obj):
    return sha256(json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()

def binary_metrics(values):
    if not values:return None
    n=len(values)
    return {"n":n,"brier":sum((p-y)**2 for p,y in values)/n,
            "log_loss":-sum(y*math.log(v15.clip(p))+(1-y)*math.log(1-v15.clip(p)) for p,y in values)/n,
            "observed":sum(y for _,y in values)/n}

def market_screen(rows,cutoff):
    """Frozen V16 predictions against each market's prior-day league baseline.
    Same eligible sample per comparison, no fit or threshold tuning."""
    G=defaultdict(v15.History); H=defaultdict(lambda:v2.History(model))
    samples={x:[[],[]] for x in MARKETS}
    total=0
    for day,group in groupby(rows,key=lambda r:r[0]):
        matches=list(group)
        if day>=cutoff:raise ValueError("Same-day or future history")
        if day>=cutoff-timedelta(days=v8.EVAL_DAYS):
            for d,c,h,a,hg,ag in matches:
                total+=1
                p,_=v16.model_values(G,H,c,d,h,a)
                base={}
                f=G[c].signals(d,h,a) if c in G else None
                if f:
                    t,w=f[0]
                    base.update(o05=1-t[0],home=w[0],draw=w[1],away=w[2])
                f2=H[c].features(d,h,a) if c in H else None
                if f2:base["o15"]=f2["league"]
                outcomes={"o05":int(hg+ag>=1),"o15":int(hg+ag>=2),
                          "home":int(hg>ag),"away":int(hg<ag),"draw":int(hg==ag)}
                for k in MARKETS:
                    if k in p and k in base:
                        y=outcomes[k]
                        samples[k][0].append((p[k][0],y));samples[k][1].append((base[k],y))
        # Strict same-day isolation.
        for d,c,h,a,hg,ag in matches:
            G[c].add(v15.Game(d,c,h,a,hg,ag));H[c].add(d,h,a,hg,ag)
    out={}
    for k,(estimated,baseline) in samples.items():
        a,b=binary_metrics(estimated),binary_metrics(baseline)
        n=len(estimated);coverage=n/total if total else 0
        passed=bool(a and b and n>=v8.MIN_TEST and coverage>=v8.MIN_COVERAGE
                    and 0<a["observed"]<1 and a["brier"]<b["brier"] and a["log_loss"]<b["log_loss"])
        out[k]={"passed":passed,"coverage":coverage,"eligible":n,"total":total,"model":a,"baseline":b}
    return out

def validate_rows(code,data,cutoff):
    if not isinstance(data,list) or not data or len(data)>20000:raise ValueError("Invalid history size")
    bucket=v8.CANDIDATES[code][1]
    rows=[];seen=set();teamdays=set();tokens={}
    for x in data:
        if not isinstance(x,list) or len(x)!=6:raise ValueError("Invalid history row")
        ds,c,h,a,hg,ag=x;d=date.fromisoformat(ds)
        if c!=bucket or not v8.HISTORY_START<=d<cutoff:raise ValueError("History competition/date mismatch")
        if any(not isinstance(t,str) or not v8.token(t) or t!=v8.clean(t) for t in (h,a)):
            raise ValueError("Malformed team name")
        if v8.token(h)==v8.token(a) or any(type(g) is not int or not 0<=g<=99 for g in (hg,ag)):
            raise ValueError("Invalid score or fixture identity")
        for name in (h,a):
            token=v8.token(name)
            if token in tokens and tokens[token]!=name:raise ValueError("Ambiguous historical team token")
            tokens[token]=name
            if (d,name) in teamdays:raise ValueError("Team/day collision")
            teamdays.add((d,name))
        r=(d,c,h,a,hg,ag)
        if r[:4] in seen:raise ValueError("Duplicate fixture")
        seen.add(r[:4]);rows.append(r)
    if rows!=sorted(rows):raise ValueError("Unsorted history")
    return rows

def assess(code,blob,cutoff):
    rows,holds,labels,bad=v8.parse(code,blob,cutoff)
    r={"code":code,"country":v8.CANDIDATES[code][0],"bucket":v8.CANDIDATES[code][1],
       "provider_key":v8.CANDIDATES[code][2],"source":v8.BASE+code+".csv","source_sha256":v8.sha(blob),
       "history_rows":len(rows),"last_date":rows[-1][0].isoformat() if rows else None,
       "source_labels":labels,"holds":holds,"markets":{},"eligible_markets":[],"rows":[]}
    reasons=[]
    if holds.get("Unreviewed country or league label"):reasons.append("Unreviewed source competition label")
    if bad:reasons.append("Malformed or conflicting score evidence")
    if len(rows)<v8.MIN_HISTORY:reasons.append("Insufficient history")
    if not rows or (cutoff-rows[-1][0]).days>v8.FRESH_DAYS:reasons.append("Stale history")
    serialized=[[d.isoformat(),c,h,a,hg,ag] for d,c,h,a,hg,ag in rows]
    if not reasons:
        try:validate_rows(code,serialized,cutoff)
        except ValueError as exc:reasons.append(str(exc))
    if not reasons:
        r["markets"]=market_screen(rows,cutoff)
        r["eligible_markets"]=[k for k in MARKETS if r["markets"][k]["passed"]]
        if not r["eligible_markets"]:reasons.append("No market beats its same-sample league baseline")
    if r["eligible_markets"]:
        r["rows"]=serialized
        r["rows_sha256"]=digest(serialized)
    r["status"]="paper_candidate" if r["eligible_markets"] else "held"
    r["reasons"]=reasons
    return r

def prepare(download=False):
    stamp=datetime.now(UTC)
    if download:
        cutoff=stamp.date();codes=list(v8.CANDIDATES);folder=None;stamps={}
    else:
        latest=json.loads((v8.STORE/"latest_report.json").read_text(encoding="utf-8"))
        if latest.get("version")!="8.2":raise RuntimeError("Expected V8.2 latest report")
        folder,cutoff,codes,stamps=v8.replay_source(latest["batch_id"])
        if (stamp.date()-cutoff).days>MAX_PACK_AGE:raise RuntimeError("Archive older than 14 days; use --download")
    reports=[]
    for code in codes:
        try:
            blob=v8.fetch_csv(code) if download else (folder/(code+".csv")).read_bytes()
            if not blob or len(blob)>v8.MAX_BYTES:raise ValueError("Source size")
            if folder is not None and (not stamps.get(code) or v8.sha(blob)!=stamps[code]):
                raise ValueError("Archive hash mismatch")
            r=assess(code,blob,cutoff)
        except Exception as exc:
            country,bucket,key,*_=v8.CANDIDATES[code]
            r={"code":code,"country":country,"bucket":bucket,"provider_key":key,"status":"held",
               "eligible_markets":[],"rows":[],"history_rows":0,"reasons":[type(exc).__name__+": "+str(exc)[:180]]}
        reports.append(r)
        print(code,"|",r["history_rows"],"history rows |",", ".join(r["eligible_markets"]) or "HELD",
              "|","; ".join(r["reasons"]) or "retrospective market screen passed",flush=True)
    doc={"version":VERSION,"cutoff":cutoff.isoformat(),"source_batch":None if download else folder.name,
         "created_utc":stamp.isoformat(),"paper_only":True,"reports":reports}
    doc["pack_sha256"]=digest(doc)
    # Never replace the existing good pack with a totally failed download.
    if not any(r["eligible_markets"] for r in reports):
        print("No markets passed historical screening. No new pack published.")
        return None
    v8.atomic_json(PACK,doc)
    print("Saved:",PACK,"| paper-candidate leagues:",sum(bool(r["eligible_markets"]) for r in reports))
    print("No API fixture credits consumed, no database writes, no production promotion.")
    return doc

def _load_pack(stamp,path=None):
    path=path or PACK
    if not path.is_file():return {},[],"No V19 historical pack installed."
    try:
        if path.stat().st_size>MAX_PACK:raise ValueError("Pack size")
        doc=json.loads(path.read_text(encoding="utf-8"))
        if doc.get("version")!=VERSION or doc.get("paper_only") is not True:raise ValueError("Pack version")
        check=doc.pop("pack_sha256")
        if digest(doc)!=check:raise ValueError("Pack checksum")
        cutoff=date.fromisoformat(doc["cutoff"])
        if not 0<=(stamp.date()-cutoff).days<=MAX_PACK_AGE:raise ValueError("Pack cutoff expired or future")
        if not v16.ts(doc["created_utc"])<=stamp:raise ValueError("Future pack")
        if not isinstance(doc["reports"],list) or len(doc["reports"])>len(v8.CANDIDATES):raise ValueError("Pack reports")
        active={};seen=set()
        for r in doc["reports"]:
            code=r["code"]
            if code not in v8.CANDIDATES or code in seen:raise ValueError("Unknown or duplicate report")
            seen.add(code)
            country,bucket,key,*_=v8.CANDIDATES[code]
            if (r["country"],r["bucket"],r["provider_key"])!=(country,bucket,key) or key in BASELINE_KEYS:
                raise ValueError("Pack mapping mismatch")
            markets=r["eligible_markets"]
            if not markets:
                if r.get("rows"):raise ValueError("Held data included")
                continue
            if r["status"]!="paper_candidate" or markets!=[k for k in MARKETS if r["markets"].get(k,{}).get("passed") is True]:
                raise ValueError("Market screen mismatch")
            # Trusted committed pack, with integrity/provenance and all gates rechecked.
            # Re-evaluate actual frozen model scores to reject edited eligibility flags.
            rows=validate_rows(code,r["rows"],cutoff)
            if digest(r["rows"])!=r["rows_sha256"] or len(rows)!=r["history_rows"] or len(rows)<v8.MIN_HISTORY:
                raise ValueError("History checksum/count")
            if (stamp.date()-rows[-1][0]).days>v8.FRESH_DAYS:continue
            scores=market_screen(rows,cutoff)
            if markets!=[k for k in MARKETS if scores[k]["passed"]]:raise ValueError("Frozen market screen changed")
            active[key]={**r,"history":rows,"roster":v8.roster(rows,stamp.date()),"market_scores":scores}
        return active,doc["reports"],"Historical screens only; new leagues remain experimental paper research."
    except Exception as exc:
        print("V19 pack held:",type(exc).__name__,flush=True)
        return {},[],"Historical pack held: "+type(exc).__name__+". Refresh or verify the pack."

_PACK_CACHE={}
def load_pack(stamp,path=None):
    if path is not None:
        return _load_pack(stamp,path)
    try:
        st=PACK.stat()
        key=(str(PACK),st.st_mtime_ns,st.st_size,stamp.date())
    except OSError:
        return _load_pack(stamp)
    if key not in _PACK_CACHE:
        result=_load_pack(stamp)
        _PACK_CACHE.clear()
        # Cache a successfully verified pack for this UTC day, not failures.
        if result[0]:_PACK_CACHE[key]=result
        return result
    return _PACK_CACHE[key]

def exact_team(name,entry,day,venue):
    if not isinstance(name,str) or not name.strip():return None
    r=v8.probe_team(name,entry["roster"],day,venue)
    return r["history_name"] if r["status"]=="exact_name_with_history" else None

@contextmanager
def mappings(active):
    # Scope to the V19 collection child or read-only mixed preview.
    lookup={k:(r["country"],r["bucket"]) for k,r in active.items()}
    countries={k:dict(v) for k,v in identities.COUNTRY_LEAGUES.items()}
    for r in active.values():
        countries.setdefault(r["country"].casefold(),{})[r["bucket"].casefold()]=r["bucket"]
    with patch.dict(dino.LEAGUES,lookup),patch.dict(identities.COUNTRY_LEAGUES,countries,clear=True):
        yield

def collection_child(slot):
    stamp=dino.now();active,_,reason=load_pack(stamp)
    if not active:
        print("V19: "+reason+" Existing V18 collection retained.",flush=True)
        return v18.child(slot)
    original=v14.adapt; original_order=v18.prioritized_order; original_fetch=v14.fetch
    # Reject source ID reuse with a different competition, even between scans.
    existing={}
    with closing(v14.open_db(v18.DB)) as c:
        for eid,comp,h,a in c.execute("SELECT event_id,competition,home_team,away_team FROM fixtures WHERE event_id LIKE 'dino:%'"):
            existing[eid]=(comp,h,a)
    def adapt(e,league,as_of,received):
        if league not in active:return original(e,league,as_of,received)
        r=active[league]
        try:
            h=e["home"]["name"];a=e["away"]["name"]
            H=exact_team(h,r,received.date(),"home");A=exact_team(a,r,received.date(),"away")
            if not H or not A or H==A:return None
            eid="dino:"+e["id"]
            expected=(r["country"]+" - "+r["bucket"],H,A)
            if eid in existing and existing[eid]!=expected:return None
        except (ValueError,TypeError,KeyError,AttributeError):return None
        # Case/space-normalized *exact* historical name only; original raw
        # provider names, event/market IDs and source timestamps retained.
        with patch.dict(v14.ALIASES,{(league,h):H,(league,a):A}):
            return original(e,league,as_of,received)
    def order(db,stamp,finish,keys):
        keys=original_order(db,stamp,finish,keys)
        # A bounded exploration opportunity every fourth half-hour, using
        # the existing shared quota, never additional credits.
        if int(v18.slot_for(stamp).timestamp())//1800%4==0:
            return sorted(keys,key=lambda k:k not in active)
        return sorted(keys,key=lambda k:k in active)
    def fetch(*args,**kwargs):
        rows,report=original_fetch(*args,**kwargs)
        leagues=report.get("league_coverage",{})
        report["v19"]=True
        report["v19_candidate_catalogued"]=sum(bool(leagues.get(k,{}).get("catalogued")) for k in active)
        report["v19_candidate_usable"]=sum(leagues.get(k,{}).get("usable",0) for k in active)
        if type(report.get("catalogue_leagues")) is int:
            report["unsupported_catalogue_count"]=report["catalogue_leagues"]-sum(bool(leagues.get(k,{}).get("catalogued")) for k in BASELINE_KEYS)
        return rows,report
    with mappings(active),patch.object(v14,"adapt",adapt),patch.object(v14,"fetch",fetch),patch.object(v18,"prioritized_order",order):
        return v18.child(slot)

def launch(slot):
    try:
        p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--fixture-child",slot.isoformat()],
            cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            timeout=110,encoding="utf-8",errors="replace")
        lines=[x[len(v18.PREFIX):] for x in p.stdout.splitlines() if x.startswith(v18.PREFIX)]
        if p.returncode or len(lines)!=1:raise RuntimeError("V19 child failed")
        return json.loads(lines[0])
    except Exception as exc:return credit.failure(exc)

def load_for_preview(base,active):
    m,g,h,n=base
    for entry in active.values():
        bucket=entry["bucket"]
        if bucket in g or bucket in h:raise ValueError("Candidate history overlaps baseline scope")
        for d,c,H,A,hg,ag in entry["history"]:
            g[c].add(v15.Game(d,c,H,A,hg,ag));h[c].add(d,H,A,hg,ag);n+=1
    return m,g,h,n

def configure_preview():
    v17.configure_backend()
    old=v16.eligible_candidates; original_identity=v16.identity; original_values=v16.model_values
    if getattr(old,"_v19",False):return
    def candidates(db,settings,stamp,history=None,clock=None):
        active,reports,reason=load_pack(stamp)
        base=history or v16.load_histories(db,stamp)
        if not active:
            rows,report=old(db,settings,stamp,history=base,clock=clock)
        else:
            lookup={r["bucket"]:r for r in active.values()}
            merged=load_for_preview(base,active)
            def identity(row,stamp,max_age,model):
                f,why=original_identity(row,stamp,max_age,model)
                if not f or f["league"] not in lookup:return f,why
                entry=lookup[f["league"]];names=f["raw"].get("_provider_names")
                if not isinstance(names,list) or len(names)!=2:return None,"V19 provider names missing"
                H=exact_team(names[0],entry,stamp.date(),"home");A=exact_team(names[1],entry,stamp.date(),"away")
                if not H or not A or H==A or (H,A)!=(f["home"],f["away"]):
                    return None,"V19 exact history identity held"
                f.update(H=H,A=A,key=(f["league"],f["kickoff"].astimezone(v16.WAT).date(),*sorted((H,A))))
                return f,None
            def values(g,h,league,day,H,A):
                probs,evidence=original_values(g,h,league,day,H,A)
                if league in lookup:
                    approved=set(lookup[league]["eligible_markets"])
                    probs={k:(p,name+" · V19 paper candidate") for k,(p,name) in probs.items() if k in approved}
                return probs,evidence
            with mappings(active),patch.object(v16,"identity",identity),patch.object(v16,"model_values",values):
                rows,report=old(db,settings,stamp,history=merged,clock=clock)
        report["v19_expansion"]={"active":list(active),"reports":reports,"reason":reason,
                "live":((report.get("collection") or {}).get("league_coverage",{}))}
        return rows,report
    candidates._v19=True; candidates._v17=True
    v16.eligible_candidates=candidates
    render=v16.render
    def expanded(settings,rows=None,report=None,error=None):
        html=render(settings,rows,report,error)
        html=html.replace("Full-time real-football research · V17","Full-time real-football research · V19").replace("Full-time real-football research · V18","Full-time real-football research · V19").replace("and no new league mapping.","and no production promotion of V19 paper candidates.")
        if report and "v19_expansion" in report:
            r=report["v19_expansion"]
            card='<section class="card"><h2>V19 · International league screening</h2><p>'+escape(r["reason"])+'</p><p>Existing 19 leagues + '+str(len(r["active"]))+' historical paper candidates. Actual fixture availability requires fresh source evidence.</p><div style="overflow-x:auto"><table><thead><tr><th>Competition</th><th>Historical rows</th><th>Markets passed</th><th>Latest scan returned / usable</th><th>State</th></tr></thead><tbody>'
            for e in r["reports"]:
                label=", ".join(v16.LABELS[k] for k in e.get("eligible_markets",[]) if k in v16.LABELS) or "None"
                state="Paper candidate" if e["provider_key"] in r["active"] else "; ".join(e.get("reasons",[])) or "Held"
                live=r["live"].get(e["provider_key"],{})
                scans=(str(live.get("returned",0))+" / "+str(live.get("usable",0))) if live else "Not reported"
                card+="<tr><td>"+escape(e["bucket"])+"</td><td>"+str(e.get("history_rows",0))+"</td><td>"+escape(label)+"</td><td>"+escape(scans)+"</td><td>"+escape(state)+"</td></tr>"
            card+="</tbody></table></div><p>No live performance claim, and no production model promotion.</p></section>"
            html=html.replace("</main>",card+"</main>",1)
        return html
    v16.render=expanded

def serve():
    configure_preview()
    v18.run_child=launch
    print("V19: screened international paper leagues; V18 shared quota and original production gates retained.",flush=True)
    v18.serve()

def selftest():
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from random import Random
    cutoff=date(2026,12,26)
    stamp=datetime(2026,12,26,12,tzinfo=UTC)
    country,bucket,key,*_=v8.CANDIDATES["POL"]
    # Synthetic long-running league, prior-day walk-forward, no real claims.
    rng=Random(57);teams=["Test Club "+str(i) for i in range(16)]
    buf=["Country,League,Season,Date,Home,Away,HG,AG,Res"]
    d=date(2023,1,3)
    while d<cutoff:
        t=list(range(16));rng.shuffle(t)
        for h,a in zip(t[::2],t[1::2]):
            # Unequal synthetic abilities, plus variation.
            hg=max(0,min(6,round(2.4+(h-a)*.14+rng.uniform(-1.5,1.5))))
            ag=max(0,min(6,round(1.8+(a-h)*.14+rng.uniform(-1.5,1.5))))
            buf.append(",".join((country,"Ekstraklasa","test",d.strftime("%d/%m/%Y"),teams[h],teams[a],str(hg),str(ag),"H" if hg>ag else "A" if hg<ag else "D")))
        d+=timedelta(days=7)
    blob=("\n".join(buf)+"\n").encode()
    r=assess("POL",blob,cutoff)
    assert r["history_rows"]>1000 and set(r["markets"])==set(MARKETS)
    assert r["eligible_markets"],r["markets"]
    assert all(r["markets"][k]["eligible"]>=100 for k in r["eligible_markets"])
    assert "poland_ekstraklasa" not in dino.LEAGUES
    with TemporaryDirectory() as td:
        pack=Path(td)/"pack.json"
        doc={"version":VERSION,"cutoff":cutoff.isoformat(),"paper_only":True,
             "created_utc":stamp.isoformat(),"reports":[r]}
        doc["pack_sha256"]=digest(doc)
        v8.atomic_json(pack,doc)
        active,reports,msg=load_pack(stamp,pack)
        assert key in active and len(reports)==1,msg
        entry=active[key]
        assert exact_team(teams[0].lower(),entry,cutoff,"home")==teams[0]
        assert exact_team("Test Club invented",entry,cutoff,"home") is None
        bad=json.loads(pack.read_text());bad["reports"][0]["rows"][0][4]+=1
        v8.atomic_json(pack,bad)
        assert not load_pack(stamp,pack)[0]
        v8.atomic_json(pack,doc)
        assert not load_pack(stamp+timedelta(days=15),pack)[0]
        # Actual V14 adaptation and V16 identity gate work for the new scope
        # only while the mapping is active; no production mutation remains.
        ko=stamp+timedelta(hours=2)
        def total(line):
            return {"key":"total","period":"game","line":line,"paused":False,"updated_at":stamp.isoformat(),
                    "outcomes":[{"side":"over","point":line,"price":"1.20"},{"side":"under","point":line,"price":"4.50"}]}
        event={"id":"b"*32,"sport":"soccer","kind":"game","league":key,"status":"scheduled","live":False,
               "start_time":ko.isoformat(),"home":{"id":"h","name":teams[0]},"away":{"id":"a","name":teams[15]},
               "books":[{"key":dino.BOOK,"markets":[total("0.5"),total("1.5")]}]}
        with mappings(active):
            x,odds,observed=v14.adapt(event,key,stamp,stamp)
            assert x["competition"]==country+" - "+bucket and len(odds)==4
            raw=x["raw"]
            row=(x["event_id"],x["competition"],x["home"],x["away"],x["kickoff"],raw,observed,"not start")
            f,why=v16.identity(row,stamp+timedelta(seconds=1),timedelta(minutes=30),model)
            assert f is not None,why
            assert f["league"]==bucket
        assert key not in dino.LEAGUES
        assert identities.fixture_history_competition(raw) is None
        assert v16.identity(row,stamp+timedelta(seconds=1),timedelta(minutes=30),model)[0] is None
        assert not assess("POL",blob+b"\nPoland,Wrong League,test,20/12/2026,A,B,1,0,H\n",cutoff)["eligible_markets"]
        # Exercise actual V16 research scan with scoped history and prices.
        import sqlite3
        from src.db import SCHEMA,_migrate
        db=Path(td)/"preview.db"
        with closing(sqlite3.connect(db)) as c,c:
            c.executescript(SCHEMA);_migrate(c)
        with mappings(active):
            dino.persist(db,[(x,odds,observed)])
        settings=v16.Settings(window="today",minimum=50,markets=tuple(r["eligible_markets"]))
        configure_preview()
        base=(model,defaultdict(v15.History),defaultdict(lambda:v2.History(model)),0)
        with patch(__name__+".load_pack",return_value=(active,reports,msg)):
            candidates,report=v16.eligible_candidates(db,settings,stamp+timedelta(seconds=1),history=base)
            assert report["fresh"]==1 and report["v19_expansion"]["active"]==[key],report
            assert all(c.code in r["eligible_markets"] and "V19 paper candidate" in c.model for c in candidates)
            rendered=v16.render(settings,candidates,report)
            assert "V19 · International league screening" in rendered
        assert key not in dino.LEAGUES and identities.fixture_history_competition(raw) is None

    print("PASS: actual frozen-model per-market chronological screening, pack tamper/expiry holds, exact team names, source and market parsing, scoped candidate mapping and production isolation.")
    print("Synthetic data only. Live candidate leagues, source coverage and accuracy not tested.")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    m.add_argument("--self-test",action="store_true")
    m.add_argument("--prepare",action="store_true")
    m.add_argument("--download",action="store_true")
    m.add_argument("--serve",action="store_true")
    m.add_argument("--fixture-child")
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.prepare:prepare()
    elif a.download:prepare(True)
    elif a.serve:serve()
    else:collection_child(a.fixture_child)

if __name__=="__main__":
    main()
