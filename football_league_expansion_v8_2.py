"""V8.2 international league expansion: exact out-of-scope exclusions and candidate identity probe.

Run in the main football engine folder:
    python football_league_expansion_v8_2.py --self-test
    python football_league_expansion_v8_2.py --download
    python football_league_expansion_v8_2.py --replay BATCH_ID
    python football_league_expansion_v8_2.py --report
    python football_league_expansion_v8_2.py --probe
Optional --league CODE ... limits download to named candidates.
No changes to live model, SQLite, cloud setup or prediction journals.
Only optional --probe uses fixture credits (at most 8), never --replay.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import csv
import getpass
import io
from itertools import groupby
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unicodedata
from urllib.parse import urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "data" / "league_expansion_v8"
BASE = "https://football-data.co.uk/new/"
MAX_BYTES = 12_000_000
# Provider keys appeared in the user's Dec 26 Dino soccer catalogue.
# Competition buckets are unique, avoiding same-name country collisions.
# CSV labels are explicit candidate aliases; unrecognised labels are held for review.
CANDIDATES = {
    "ARG": ("Argentina", "Argentina Primera Division", "argentina_primera_division",
            ("Argentina",), ("Primera Division", "Primera División", "Liga Profesional", "Liga Profesional de Futbol")),
    "AUT": ("Austria", "Austria Bundesliga", "austria_bundesliga",
            ("Austria",), ("Bundesliga",)),
    "BRA": ("Brazil", "Brazil Serie A", "brazil_campeonato",
            ("Brazil",), ("Serie A", "Série A")),
    "DNK": ("Denmark", "Denmark Superliga", "denmark_superliga",
            ("Denmark",), ("Superliga", "Superligaen", "Super League")),
    "JPN": ("Japan", "Japan J1 League", "japan_j_league",
            ("Japan",), ("J1 League", "J League", "J-League", "J-League Division 1", "J League Division 1", "J-League 1")),
    "MEX": ("Mexico", "Mexico Liga MX", "mexico_ligamx",
            ("Mexico",), ("Liga MX", "Primera Division", "Primera División")),
    "NOR": ("Norway", "Norway Eliteserien", "norway_eliteserien",
            ("Norway",), ("Eliteserien", "Tippeligaen")),
    "POL": ("Poland", "Poland Ekstraklasa", "poland_ekstraklasa",
            ("Poland",), ("Ekstraklasa",)),
    "ROU": ("Romania", "Romania Liga 1", "romania_liga_1",
            ("Romania",), ("Liga 1", "Liga I", "Super Liga", "SuperLiga", "Super League")),
    "RUS": ("Russia", "Russia Premier League", "russia_premier_league",
            ("Russia",), ("Premier League",)),
    "SWZ": ("Switzerland", "Switzerland Super League", "switzerland_superleague",
            ("Switzerland",), ("Super League",)),
    "USA": ("USA", "USA MLS", "usa_mls",
            ("USA", "United States", "United States of America"), ("MLS", "Major League Soccer")),
}
# Confirmed distinct competitions, not aliases of the target top division.
# Source labels observed in user V8.1 logs. Keep unknown labels fail-closed.
# AFA: https://www.afa.com.ar/campeonatos/posts/la-liga-profesional-de-futbol-y-copa-argentina-tres-protagonistas-para-cuatro-titulos
# SFL: https://sfl.ch/histoire-en-bref
OUT_OF_SCOPE = {"ARG": {("argentina","copa de la liga profesional")},
                "SWZ": {("switzerland","challenge league")}}
REQUIRED = {"Country","League","Season","Date","Home","Away","HG","AG","Res"}
# Fixed, not optimized against the downloaded archive.
MIN_TEST = 100
MIN_COVERAGE = .60
MIN_HISTORY = 300
FRESH_DAYS = 120
EVAL_DAYS = 365
HISTORY_START = date(2023,1,1)


def utcnow():
    return datetime.now(timezone.utc)


def sha(blob):
    return sha256(blob).hexdigest()


def clean(s):
    return unicodedata.normalize("NFC",s.strip())


def token(s):
    return " ".join(clean(s).casefold().split())


def day_of(s):
    for fmt in ("%d/%m/%Y","%d/%m/%y","%Y-%m-%d"):
        try:
            val=datetime.strptime(s.strip(),fmt).date()
            if val.year<1900: raise ValueError("Date before 1900")
            return val
        except (AttributeError,TypeError,ValueError):
            pass
    raise ValueError("Unrecognised date")


def fetch_csv(code):
    # Public source only; no credentials, no odds queries, no HTML extraction.
    u=BASE+code+".csv"
    req=Request(u, headers={"User-Agent":"FootballResearchEngine/8 (historical research)", 
                            "Accept":"text/csv,text/plain,application/octet-stream,*/*"})
    with urlopen(req,timeout=30) as reply:
        final=urlparse(reply.geturl())
        if final.scheme!="https" or final.hostname not in ("football-data.co.uk","www.football-data.co.uk"):
            raise ValueError("Unexpected source redirect")
        if reply.status!=200:
            raise ValueError("HTTP "+str(reply.status))
        blob=reply.read(MAX_BYTES+1)
        if not blob or len(blob)>MAX_BYTES:
            raise ValueError("Empty or oversized history file")
        return blob


def parse(code,blob,cutoff):
    country,bucket,provider,countries,leagues=CANDIDATES[code]
    try: content=blob.decode("utf-8-sig")
    except UnicodeDecodeError: content=blob.decode("cp1252")
    # Read only the identity and result columns by explicit position.
    # Providers may repeat optional odds columns or append blank headings.
    # Required headings must still be unique, including potential case/space variants.
    reader=csv.reader(io.StringIO(content,newline=""),strict=True)
    try: header=[x.strip() for x in next(reader)]
    except StopIteration: raise ValueError("Empty CSV")
    norm=Counter(x.casefold() for x in header)
    missing=sorted(k for k in REQUIRED if k not in header)
    ambiguous=sorted(k for k in REQUIRED if norm[k.casefold()]>1)
    if ambiguous:
        raise ValueError("Ambiguous required CSV headers: "+", ".join(ambiguous))
    if missing:
        raise ValueError("Required CSV headers missing: "+", ".join(missing))
    idx={k:header.index(k) for k in REQUIRED}
    last=max(idx.values())
    optional_dupes={name:n-1 for name,n in Counter(header).items() if n>1 and name not in REQUIRED}
    allow_country={token(x) for x in countries}
    allow_league={token(x) for x in leagues}
    observed=Counter()
    holds=Counter()
    if optional_dupes:
        holds["Ignored repeated unused header positions"]=sum(optional_dupes.values())
    known={}
    teamdays=set()
    bad=[]
    for line,fields in enumerate(reader,2):
        if not any(x.strip() for x in fields):
            continue
        if len(fields)<=last:
            holds["Missing required row fields"]+=1
            bad.append(line)
            continue
        row={k:fields[i] for k,i in idx.items()}
        if not any(row[k].strip() for k in REQUIRED):
            continue
        # no fuzzy identity matching or cross-league pooling
        c=(row.get("Country") or "").strip()
        lg=(row.get("League") or "").strip()
        observed[(c,lg)]+=1
        label=(token(c),token(lg))
        if label in OUT_OF_SCOPE.get(code,set()):
            holds["Excluded confirmed other competition"]+=1
            continue
        if token(c) not in allow_country or token(lg) not in allow_league:
            holds["Unreviewed country or league label"]+=1
            continue
        try:
            when=day_of(row["Date"])
            if when<HISTORY_START:
                holds["Before research start"]+=1;continue
            if when>=cutoff:
                holds["Same-day or future excluded"]+=1;continue
        except ValueError:
            holds["Invalid date"]+=1
            bad.append(line)
            continue
        h=clean(row.get("Home") or ""); a=clean(row.get("Away") or "")
        hg,ag,res=((row.get(k) or "").strip() for k in ("HG","AG","Res"))
        if not hg and not ag and not res:
            holds["Unfinished or unscored"]+=1
            continue
        if not h or not a or token(h)==token(a) or not re.fullmatch(r"[0-9]{1,2}",hg) or not re.fullmatch(r"[0-9]{1,2}",ag):
            holds["Malformed result or team"]+=1
            bad.append(line)
            continue
        hg,ag=int(hg),int(ag)
        expected="H" if hg>ag else "A" if hg<ag else "D"
        if res!=expected:
            holds["Result-score conflict"]+=1
            bad.append(line)
            continue
        identity=(when,h,a)
        if identity in known:
            if known[identity]!=(hg,ag):
                holds["Conflicting duplicate"]+=1
                bad.append(line)
            else:
                holds["Exact duplicate skipped"]+=1
            continue
        # A club appearing twice on one calendar day is suspicious; fail the
        # candidate rather than inventing kickoff order, deduping or blending.
        if (when,h) in teamdays or (when,a) in teamdays:
            holds["Same-day team collision"]+=1
            bad.append(line)
            continue
        teamdays.update(((when,h),(when,a)))
        known[identity]=(hg,ag)
    rows=sorted((day,bucket,h,a,hg,ag) for (day,h,a),(hg,ag) in known.items())
    return rows, dict(holds), [
        {"country":c,"league":lg,"rows":n} for (c,lg),n in sorted(observed.items())], bad[:10]


def metrics(pairs):
    if not pairs:return None
    n=len(pairs)
    hit=sum(y for _,y in pairs)
    strong=[(p,y) for p,y in pairs if p>=.80]
    k=sum(y for _,y in strong); m=len(strong)
    z=1.96
    lower=None
    if m:
        p=k/m
        lower=(p+z*z/(2*m)-z*math.sqrt(p*(1-p)/m+z*z/(4*m*m)))/(1+z*z/m)
    return {"n":n,"observed_over15":hit/n,"mean_probability":sum(p for p,_ in pairs)/n,
            "brier":sum((p-y)**2 for p,y in pairs)/n,
            "log_loss":-sum(y*math.log(max(.001,min(.999,p)))+
                            (1-y)*math.log(max(.001,min(.999,1-p))) for p,y in pairs)/n,
            "threshold_80_n":m,"threshold_80_hits":k,"threshold_80_rate":k/m if m else None,
            "threshold_80_wilson_lower_nominal":lower}


def evaluate(rows,cutoff,history_class,model,trace=None):
    # Reuse the installed challenger feature class and frozen Hybrid V2 maths.
    # Score all eligible matches during the last 365 days, with strictly prior
    # day evidence. No calibration or fitting on the test window.
    from collections import defaultdict
    histories=defaultdict(lambda:history_class(model))
    pairs={"league":[],"hybrid_v2":[],"challenger_raw":[]}
    total=0; held=0; eval_start=max(HISTORY_START,cutoff-timedelta(days=EVAL_DAYS))
    for day,batch in groupby(rows,key=lambda r:r[0]):
        batch=list(batch)
        if day>=cutoff: raise ValueError("Evaluation contains same-day/future row")
        for _,comp,h,a,hg,ag in batch:
            if day<eval_start:continue
            total+=1
            f=histories[comp].features(day,h,a)
            if f is None:
                held+=1;continue
            y=int(hg+ag>=2)
            vals=(f["league"],f["legacy"],f["raw"])
            if any(not math.isfinite(p) or not 0<=p<=1 for p in vals):
                raise ValueError("Invalid model probability")
            for name,p in zip(pairs,vals):
                pairs[name].append((p,y))
            if trace is not None:trace.append((day,h,a,*vals,y))
        # The entire day is added only AFTER its forecasts are computed.
        for _,comp,h,a,hg,ag in batch:
            histories[comp].add(day,h,a,hg,ag)
    data={k:metrics(v) for k,v in pairs.items()}
    n=len(pairs["league"])
    return {"window_start":eval_start.isoformat(),"window_end_exclusive":cutoff.isoformat(),
            "total_test":total,"eligible":n,"held":held,"coverage":n/total if total else 0,
            "metrics":data}


def roster(rows,cutoff):
    # Exact names observed recently; this is a historical list, not a confirmed
    # current roster. Provider abbreviations require separate identity review.
    counts=defaultdict(lambda:{"matches":0,"home":0,"away":0,"last":None})
    for d,_,h,a,_,_ in rows:
        if (cutoff-d).days>365:continue
        for team,venue in ((h,"home"),(a,"away")):
            s=counts[team];s["matches"]+=1;s[venue]+=1;s["last"]=d.isoformat()
    return [{"team":t,**s} for t,s in sorted(counts.items())]


def assess(code,blob,cutoff,history_class,model):
    country,bucket,provider,_,_=CANDIDATES[code]
    rows,holds,seen,bad=parse(code,blob,cutoff)
    report={"code":code,"country":country,"candidate_bucket":bucket,"dino_key":provider,
            "source":BASE+code+".csv","sha256":sha(blob),"rows":len(rows),
            "observed_labels":seen, "holds":holds,"malformed_examples":bad,
            "first_date":rows[0][0].isoformat() if rows else None,
            "last_date":rows[-1][0].isoformat() if rows else None,
            "recent_team_names":roster(rows,cutoff), "status":"held"}
    reasons=[]
    if holds.get("Unreviewed country or league label"):
        reasons.append("Unreviewed CSV competition identity")
    if bad:
        reasons.append("Malformed or conflicting result evidence")
    if len(rows)<MIN_HISTORY:
        reasons.append("Too little usable history")
    if not rows or (cutoff-rows[-1][0]).days>FRESH_DAYS:
        reasons.append("No recent completed match history")
    # Fail closed on data identity/conflicts; no misleading metrics from a partial sample.
    if reasons:
        report["reasons"]=reasons
        return rows,report
    ev=evaluate(rows,cutoff,history_class,model)
    report["backtest"]=ev
    m=ev["metrics"]
    if ev["eligible"]<MIN_TEST: reasons.append("Insufficient chronological evaluation sample")
    if ev["coverage"]<MIN_COVERAGE: reasons.append("Insufficient history coverage")
    if m["league"] is None or m["hybrid_v2"] is None:
        reasons.append("No comparable scores")
    elif not (m["hybrid_v2"]["brier"]<m["league"]["brier"] and
              m["hybrid_v2"]["log_loss"]<m["league"]["log_loss"]):
        reasons.append("Frozen Hybrid V2 did not beat league baseline on both metrics")
    report["status"]="candidate_only" if not reasons else "held"
    report["reasons"]=reasons if reasons else [
        "Historical screening passed; live SportyBet product, team identities and prospective validation still required"]
    return rows,report


def dependencies():
    from src import model
    from over15_intelligence_v2 import History
    if model.MODEL_VERSION!="hybrid_v2":
        raise ValueError("Expected installed Hybrid V2 model")
    return History,model


def atomic_json(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=path.parent,
                                     prefix=path.name+".",suffix=".tmp",delete=False) as f:
        tmp=Path(f.name);json.dump(data,f,ensure_ascii=False,sort_keys=True,indent=2,allow_nan=False)
    try:os.replace(tmp,path)
    finally:
        if tmp.exists():tmp.unlink()


def print_one(r):
    back=r.get("backtest",{}); met=back.get("metrics",{})
    def fmt(name):
        x=met.get(name)
        return f'{x["brier"]:.6f}/{x["log_loss"]:.6f}' if x else "-"
    print(f'{r["code"]:3} | {r["candidate_bucket"]:25} | rows={r.get("rows",0):5} | '
          f'last={r.get("last_date") or "-"} | eligible={back.get("eligible",0):4} | '
          f'coverage={back.get("coverage",0):.1%} | {r["status"]}',flush=True)
    if back:
        print("    Brier / Log loss: league",fmt("league"),"| Hybrid V2",fmt("hybrid_v2"),
              "| raw challenger",fmt("challenger_raw"),flush=True)
    if met.get("hybrid_v2"):
        h=met["hybrid_v2"]
        print(f'    Historical O1.5 prevalence: {h["observed_over15"]:.1%}; '
              f'P>=80% subset N={h["threshold_80_n"]}, hits={h["threshold_80_hits"]}',flush=True)
    print("    "+"; ".join(r.get("reasons",[])),flush=True)
    excluded=r.get("holds",{}).get("Excluded confirmed other competition",0)
    if excluded: print("    Excluded confirmed unrelated competition rows:",excluded,flush=True)
    ignored=r.get("holds",{}).get("Ignored repeated unused header positions",0)
    if ignored:
        print("    Ignored duplicate optional/blank header positions:",ignored,flush=True)
    if r.get("holds",{}).get("Unreviewed country or league label"):
        print("    CSV labels:", [(x["country"],x["league"],x["rows"]) for x in r["observed_labels"]],flush=True)


def replay_source(batch_id):
    if not re.fullmatch(r"[0-9]{8}_[0-9]{6}_[0-9]{6}",batch_id):
        raise ValueError("Invalid batch ID; use the exact ID printed by V8")
    folder=STORE/"batches"/batch_id
    original=json.loads((folder/"report.json").read_text(encoding="utf-8"))
    if original.get("batch_id")!=batch_id or original.get("research_only") is not True:
        raise ValueError("Not a V8 research batch")
    if original.get("complete") is not True:
        raise ValueError("Original batch incomplete; finish a fresh download")
    codes=original.get("codes_requested")
    if not isinstance(codes,list) or not codes or any(not isinstance(c,str) or c not in CANDIDATES for c in codes) or len(set(codes))!=len(codes):
        raise ValueError("Invalid source batch candidate list")
    cutoff=date.fromisoformat(original["cutoff"])
    if not HISTORY_START<cutoff<=utcnow().date():
        raise ValueError("Invalid historical cutoff")
    stamps={r["code"]:r.get("sha256") for r in original["leagues"]}
    return folder,cutoff,codes,stamps


def run_batch(codes=None,source_batch=None):
    History,model=dependencies()
    stamp=utcnow(); cutoff=stamp.date()
    folder=None;stamps={}
    if source_batch is not None:
        folder,cutoff,old_codes,stamps=replay_source(source_batch)
        if codes is not None and not set(codes).issubset(old_codes):
            raise ValueError("Selected league absent from source batch")
        codes=codes or old_codes
    else:
        codes=codes or list(CANDIDATES)
    batch=STORE/"batches"/stamp.strftime("%Y%m%d_%H%M%S_%f")
    batch.mkdir(parents=True,exist_ok=False)
    reports=[]
    for i,code in enumerate(codes):
        if i and folder is None:time.sleep(1.0)
        print(("Replaying saved "+code if folder else "Downloading "+code+" from "+BASE+code+".csv"),flush=True)
        blob=None
        try:
            if folder is not None:
                local=folder/(code+".csv")
                with local.open("rb") as f:blob=f.read(MAX_BYTES+1)
                if not blob or len(blob)>MAX_BYTES:raise ValueError("Saved CSV empty or oversized")
                if stamps.get(code) and sha(blob)!=stamps[code]:
                    raise ValueError("Saved CSV no longer matches recorded SHA256")
            else:
                blob=fetch_csv(code)
            (batch/(code+".csv")).write_bytes(blob)
            rows,r=assess(code,blob,cutoff,History,model)
            out=batch/(code+"_scores.csv")
            with out.open("w",encoding="utf-8",newline="") as f:
                w=csv.writer(f);w.writerow(["date","competition","home","away","home_goals","away_goals"])
                w.writerows((d.isoformat(),c,h,a,hg,ag) for d,c,h,a,hg,ag in rows)
            r["staged_score_sha256"]=sha(out.read_bytes())
        except Exception as exc:
            r={"code":code,"candidate_bucket":CANDIDATES[code][1],"dino_key":CANDIDATES[code][2],
               "status":"failed","reasons":[type(exc).__name__+": "+str(exc)[:300]],"rows":0}
            if blob is not None:r["sha256"]=sha(blob)
        reports.append(r);print_one(r)
        doc={"created_utc":stamp.isoformat(),"cutoff":cutoff.isoformat(),"batch_id":batch.name,
             "version":"8.2","source_batch":source_batch,"research_only":True,
             "model":"Hybrid V2 and raw challenger, unchanged formulas",
             "criteria":{"minimum_history":MIN_HISTORY,"min_eligible":MIN_TEST,
                         "min_coverage":MIN_COVERAGE,"max_history_age_days":FRESH_DAYS,"eval_days":EVAL_DAYS},
             "codes_requested":codes,"complete":len(reports)==len(codes),"leagues":reports}
        atomic_json(batch/"report.json",doc)
    atomic_json(STORE/"latest_report.json",doc)
    show(doc,details=False)
    print("Saved batch:",batch)
    if folder is not None:print("Original archive preserved; no network calls made.")
    print("No production data changed. Candidate_only means eligible for identity review, not approval.")
    return doc


def show(doc,details=True):
    print("\nV8.2 | INTERNATIONAL LEAGUE EXPANSION | PAPER RESEARCH ONLY")
    print("Batch:",doc["batch_id"],"| prior-day UTC cutoff:",doc["cutoff"])
    if details:
        for r in doc["leagues"]:print_one(r)
    counts=Counter(r["status"] for r in doc["leagues"])
    passed=[r["code"] for r in doc["leagues"] if r["status"]=="candidate_only"]
    print("Summary:",dict(counts),"| staged rows:",sum(r.get("rows",0) for r in doc["leagues"]))
    print("Historical candidates for further review:",", ".join(passed) or "None")
    print("Live fixture coverage / prediction accuracy not established. No automatic promotion.")


def probe_team(name,roster,cutoff,venue):
    exact=[r for r in roster if token(r["team"])==token(name)]
    if len(exact)!=1:
        return {"source_name":name,"status":"unmatched" if not exact else "ambiguous",
                "history_name":None,"history_matches":0}
    r=exact[0]
    age=(cutoff-date.fromisoformat(r["last"])).days
    good=r["matches"]>=15 and r[venue]>=5 and 0<age<=120
    return {"source_name":name,"history_name":r["team"],"history_matches":r["matches"],
            "venue_matches":r[venue],"age_days":age,
            "status":"exact_name_with_history" if good else "history_held"}


def probe_event(e,report,as_of,received,finish):
    from datetime import timezone
    def ts(value):
        d=datetime.fromisoformat(value.replace("Z","+00:00"))
        if d.tzinfo is None:raise ValueError("Missing timezone")
        return d.astimezone(timezone.utc)
    if (e.get("sport"),e.get("kind"),e.get("league"),e.get("status"),e.get("live"))!=(
            "soccer","game",report["dino_key"],"scheduled",False):
        raise ValueError("Unexpected soccer event identity/status")
    eid=e.get("id")
    if not isinstance(eid,str) or not re.fullmatch(r"[a-f0-9]{32}",eid):
        raise ValueError("Invalid event ID")
    kickoff=ts(e["start_time"])
    if not received<kickoff<=finish:raise ValueError("Not in future probe window")
    h,a=e["home"]["name"],e["away"]["name"]
    if not isinstance(h,str) or not isinstance(a,str) or not token(h) or not token(a) or token(h)==token(a):
        raise ValueError("Invalid team names")
    books=[b for b in e.get("books",[]) if b.get("key")=="sportybet_ng"]
    if len(books)!=1:raise ValueError("Missing or ambiguous exact SportyBet NG book")
    H=probe_team(h,report["recent_team_names"],received.date(),"home")
    A=probe_team(a,report["recent_team_names"],received.date(),"away")
    markets=[m for m in books[0].get("markets",[]) if m.get("period")=="game"
             and m.get("key")=="total" and str(m.get("line"))=="1.5"]
    # No estimated or substituted odds. Market may legitimately be unavailable.
    prices=None
    if len(markets)==1 and markets[0].get("paused") is False:
        m=markets[0]
        try:
            updated=ts(m["updated_at"])
            if updated>as_of+timedelta(seconds=30) or updated>received+timedelta(seconds=30):
                raise ValueError("Market timestamp in future")
            vals={}
            for o in m["outcomes"]:
                side=o.get("side")
                if side not in ("over","under") or side in vals or float(o["point"])!=1.5:
                    raise ValueError("Wrong or repeated outcome")
                value=float(o["price"])
                if not math.isfinite(value) or value<=1:raise ValueError("Invalid price")
                vals[side]=value
            if set(vals)=={"over","under"}:prices=vals
        except (ValueError,KeyError,TypeError,AttributeError,OverflowError):
            prices=None
    return {"source_event_id":eid,"kickoff_utc":kickoff.isoformat(),
            "kickoff_wat":kickoff.astimezone(timezone(timedelta(hours=1))).isoformat(),
            "home":H,"away":A,"book":"sportybet_ng","as_of":as_of.isoformat(),
            "exact_ou15":prices,"status":"identity_review_required"}


def probe(codes=None):
    # This uses credits ONLY with an explicit --probe invocation.
    # Limit 2 priced fixtures/league; at most 8 total; never cross 50-credit reserve.
    from football_cloud_dino_v4 import request, parse_ts
    import requests
    doc=json.loads((STORE/"latest_report.json").read_text(encoding="utf-8"))
    if doc.get("version")!="8.2" or doc.get("complete") is not True:
        raise ValueError("Run completed V8.2 replay before probing")
    cutoff=date.fromisoformat(doc["cutoff"])
    if not 0<=(utcnow().date()-cutoff).days<=7:
        raise ValueError("Historical report stale; run fresh download and screening first")
    ready=[r for r in doc["leagues"] if r["status"]=="candidate_only" and (codes is None or r["code"] in codes)]
    if not ready:print("No qualifying historical candidates to probe.");return
    if len(ready)>4:
        raise ValueError("Select at most 4 candidates with --league to preserve credit budget")
    # Re-check report provenance before querying. Original archives without a
    # prior hash were hashed when assessed. No automatic history merge.
    bid=doc["batch_id"]
    if not re.fullmatch(r"[0-9]{8}_[0-9]{6}_[0-9]{6}",bid):
        raise ValueError("Invalid latest batch")
    for r in ready:
        if sha((STORE/"batches"/bid/(r["code"]+".csv")).read_bytes())!=r["sha256"]:
            raise ValueError("Archived source no longer matches report")
        if r["dino_key"]!=CANDIDATES[r["code"]][2]:
            raise ValueError("Candidate key mismatch")
    print("Identity-only probe | up to",2*len(ready),"credits | 50-credit reserve | next 14 days")
    key=(os.environ.get("DINO_API_KEY") or getpass.getpass("Dino API key (hidden): ")).strip()
    if not key:raise ValueError("API key missing")
    stamp=utcnow()
    finish=stamp+timedelta(days=14)
    results=[];used=0
    with requests.Session() as session:
        session.headers.update({"Authorization":"Bearer "+key,"Accept":"application/json"})
        catalogue,left=request(session,"/leagues",{})
        listed={x["league"] for x in catalogue["leagues"] if x.get("kind")=="game" and x.get("sport")=="soccer"}
        for r in ready:
            league=r["dino_key"];code=r["code"]
            n=min(2,8-used,max(0,left-50))
            if n<=0: print("Credit reserve or cap reached.");break
            if league not in listed:
                print(code,"not currently in provider soccer catalogue")
                results.append({"code":code,"status":"catalogue_unavailable","events":[]});continue
            body,new_left=request(session,"/odds",{"league":league,"books":"sportybet_ng",
                 "markets":"total","period":"game","alternates":"true","status":"scheduled",
                 "start_after":stamp.isoformat(),"start_before":finish.isoformat(),"limit":n})
            events=body.get("events")
            if not isinstance(events,list) or len(events)>n or not len(events)<=left-new_left<=n:
                raise ValueError("Unexpected provider event count or credit change; stop")
            used+=left-new_left;left=new_left
            received=utcnow();as_of=parse_ts(body["as_of"])
            if not received-timedelta(minutes=5)<=as_of<=received+timedelta(seconds=30):
                raise ValueError("Stale/future provider snapshot")
            records=[];seen=set();held=[]
            for e in events:
                try:
                    row=probe_event(e,r,as_of,received,finish)
                    ident=row["source_event_id"]
                    if ident in seen:raise ValueError("Duplicate source identity")
                    seen.add(ident);records.append(row)
                except (TypeError,ValueError,KeyError,AttributeError,OverflowError) as exc:
                    held.append(type(exc).__name__+": "+str(exc))
            results.append({"code":code,"status":"review" if records else "no_usable_fixture",
                            "returned":len(events),"events":records,"held":held,
                            "recent_history_names":r["recent_team_names"]})
            print(code,"returned",len(events),"| usable",len(records),"| credits remaining",left)
            for item in records:
                print("  ",item["kickoff_wat"],"|",item["home"]["source_name"],"vs",item["away"]["source_name"],
                      "| history",item["home"]["status"],"/",item["away"]["status"],
                      "| O/U 1.5",item["exact_ou15"])
            if not events:print("    No priced fixture returned in this window. No availability conclusion.")
            elif not records:print("    Events held:",held)
        remaining=left
    out={"probe_utc":stamp.isoformat(),"history_batch":bid,"credits":used,"credits_remaining":remaining,
         "source":"Dino / SportyBet NG","paper_only":True,"leagues":results}
    atomic_json(STORE/"latest_identity_probe.json",out)
    print("Probe complete | credits used:",used,"| no live engine changes.")
    print("Saved:",STORE/"latest_identity_probe.json")
    print("Exact names and odds are source evidence, not independent SportyBet verification or promotion.")
    return out


def selftest():
    History,model=dependencies()
    cutoff=date(2026,12,26)
    header="Country,League,Season,Date,Home,Away,HG,AG,Res\n"
    base="Austria,Bundesliga,2026/2027,24/12/2026,Team A,Team B,2,0,H\n"
    future="Austria,Bundesliga,2026/2027,26/12/2026,Team A,Team B,1,0,H\n"
    rows,holds,labels,bad=parse("AUT",(header+base+base+future).encode(),cutoff)
    assert len(rows)==1 and holds["Exact duplicate skipped"]==1 and holds["Same-day or future excluded"]==1 and not bad
    # Duplicate provider odds/blank columns are ignored, but required fields
    # may not be duplicated, even under a different case/spacing.
    opt_header=header.rstrip()+" ,MaxH,MaxH,,\n"
    opt_base=base.rstrip()+",1.7,1.8,,\n"
    opt_rows,opt_holds,_,opt_bad=parse("AUT",(opt_header+opt_base).encode(),cutoff)
    assert opt_rows==rows and opt_holds["Ignored repeated unused header positions"]==2 and not opt_bad
    for key in ("HG","Home","Country"," Res ","hg"):
        try:parse("AUT",(header.rstrip()+","+key+"\n"+base.rstrip()+",junk\n").encode(),cutoff)
        except ValueError as exc:assert "Ambiguous required" in str(exc)
        else:raise AssertionError("Duplicate required heading accepted")
    _,short_holds,_,short_bad=parse("AUT",(header+"Austria,Bundesliga,2026/2027,24/12/2026,Team A\n").encode(),cutoff)
    assert short_holds["Missing required row fields"]==1 and short_bad
    for text,reason in ((base+base.replace("2,0,H","0,0,D"),"Conflicting duplicate"),
                        (base.replace("2,0,H","2,0,D"),"Result-score conflict"),
                        (base.replace("Team B","Team A"),"Malformed result or team"),
                        (base+base.replace("Team B","Team C"),"Same-day team collision")):
        _,h,_,b=parse("AUT",(header+text).encode(),cutoff)
        assert h[reason]==1 and b
    _,held=assess("AUT",(header+base.replace("Bundesliga","Second Division")).encode(),
                  cutoff,History,model)
    assert held["status"]=="held" and held["holds"]["Unreviewed country or league label"]==1
    cup="Argentina,Copa De La Liga Profesional,2026,24/12/2026,Club A,Club B,1,0,H\n"
    first="Argentina,Liga Profesional,2026,25/12/2026,Club A,Club B,2,0,H\n"
    rr,hh,ll,bb=parse("ARG",(header+cup+first).encode(),cutoff)
    assert len(rr)==1 and rr[0][-2:]==(2,0) and hh["Excluded confirmed other competition"]==1 and not bb
    assert "Unreviewed country or league label" not in hh
    swiss="Switzerland,Challenge League,2026/27,24/12/2026,Club A,Club B,1,0,H\n"
    swiss_top=swiss.replace("Challenge League","Super League").replace("1,0,H","2,0,H")
    rr,hh,ll,bb=parse("SWZ",(header+swiss+swiss_top).encode(),cutoff)
    assert len(rr)==1 and rr[0][-2:]==(2,0) and hh["Excluded confirmed other competition"]==1 and not bb
    _,hh,_,_=parse("SWZ",(header+swiss.replace("Challenge League","Unknown League")).encode(),cutoff)
    assert hh["Unreviewed country or league label"]==1
    roster_data=[{"team":"Club A","matches":20,"home":10,"away":10,"last":"2026-12-25"}]
    assert probe_team("club a",roster_data,cutoff,"home")["status"]=="exact_name_with_history"
    assert probe_team("Club A FC",roster_data,cutoff,"home")["status"]=="unmatched"
    assert probe_team("Club A",roster_data+roster_data,cutoff,"home")["status"]=="ambiguous"
    # Synthetic round robin; no real-world performance claim.
    seq=[];d=cutoff-timedelta(days=730);clubs=[f"Team {i}" for i in range(12)]
    rotation=clubs[:]
    for round_no in range(130):
        for i in range(6):
            a,b=rotation[i],rotation[-i-1]
            if round_no%2:a,b=b,a
            hg=(round_no+i)%4;ag=(round_no+2*i)%3
            seq.append((d,"Austria Bundesliga",a,b,hg,ag))
        rotation=[rotation[0],rotation[-1],*rotation[1:-1]]
        d+=timedelta(days=5)
    seq.sort()
    trace=[]
    ev=evaluate(seq,cutoff,History,model,trace)
    assert ev["eligible"]>100 and ev["total_test"]>=ev["eligible"]
    assert {r["n"] for r in ev["metrics"].values()}=={ev["eligible"]}
    test_day=trace[0][0]
    changed=[(d,c,h,a,0,0) if d==test_day else (d,c,h,a,hg,ag) for d,c,h,a,hg,ag in seq]
    t2=[];evaluate(changed,cutoff,History,model,t2)
    assert [r[:-1] for r in trace if r[0]==test_day]==[r[:-1] for r in t2 if r[0]==test_day]
    assert metrics([]) is None
    print("PASS: exact out-of-scope exclusions, unknown competition holds, exact roster checks, duplicate header and score checks, chronological evaluation and original safety gates.")
    print("Live downloads, team aliases and new-league SportyBet coverage not tested.")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    for option in ("self-test","download","report","probe"):g.add_argument("--"+option,action="store_true")
    g.add_argument("--replay",metavar="BATCH_ID",help="Reprocess an existing archive without downloads")
    p.add_argument("--league",nargs="+",choices=sorted(CANDIDATES),help="Limit download or replay to selected candidates")
    a=p.parse_args()
    if a.league and not (a.download or a.replay or a.probe):p.error("--league requires --download, --replay or --probe")
    codes=list(dict.fromkeys(a.league)) if a.league else None
    if a.self_test:selftest()
    elif a.download or a.replay:run_batch(codes,a.replay)
    elif a.probe:probe(codes)
    else:show(json.loads((STORE/"latest_report.json").read_text(encoding="utf-8")))


if __name__=="__main__":main()
