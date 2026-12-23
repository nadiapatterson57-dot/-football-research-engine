"""Standalone SportyBet Nigeria VFootball paper-research engine (Python 3.10+).

Run from the project root: python vfl_research_engine.py
Optional local dashboard: python vfl_research_engine.py --serve
No network calls, bets, booking controls, or real-football database changes.
Inputs: sportybet_vfl_results_*.json, sportybet_vfl_over15_snapshot_*.json
in the script folder or data/vfl/inbox. Only the official-page snapshot schema
is accepted. All displayed times retain their source-local meaning.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

LEAGUES = ("England - Virtual", "Spain - Virtual", "Italy - Virtual",
           "Germany - Virtual", "France - Virtual")
MODELS = ("League frequency", "Team shrinkage", "H2H shrinkage")
VERSION = "vfl-paper-1.0"
EMBARGO = timedelta(minutes=60)
MIN_LEAGUE, MIN_TEAM = 60, 10
UTC = timezone.utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots(
 sha TEXT PRIMARY KEY, filename TEXT NOT NULL, kind TEXT NOT NULL,
 imported_at_utc TEXT NOT NULL, raw BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS rows(
 sha TEXT NOT NULL REFERENCES snapshots(sha), event_key TEXT NOT NULL,
 nominal_time TEXT NOT NULL, league TEXT NOT NULL, display_id TEXT NOT NULL,
 home TEXT NOT NULL, away TEXT NOT NULL, hg INTEGER, ag INTEGER,
 over_odds REAL, under_odds REAL,
 PRIMARY KEY(sha,event_key));
CREATE TABLE IF NOT EXISTS paper(
 event_key TEXT PRIMARY KEY, source_sha TEXT NOT NULL REFERENCES snapshots(sha),
 recorded_at_utc TEXT NOT NULL, kickoff_utc TEXT NOT NULL,
 model_version TEXT NOT NULL, league_p REAL NOT NULL, team_p REAL NOT NULL,
 h2h_p REAL NOT NULL, market_p REAL NOT NULL, over_odds REAL NOT NULL,
 under_odds REAL NOT NULL);
CREATE TRIGGER IF NOT EXISTS paper_no_update BEFORE UPDATE ON paper
 BEGIN SELECT RAISE(ABORT,'First paper observation is immutable'); END;
CREATE TRIGGER IF NOT EXISTS paper_no_delete BEFORE DELETE ON paper
 BEGIN SELECT RAISE(ABORT,'First paper observation is immutable'); END;
"""

def now():
    return datetime.now(UTC)

def ensure(ok, message):
    if not ok:
        raise ValueError(message)

def percent(x):
    return "N/A" if x is None else f"{100*x:.2f}%"

def price(x):
    return f"{x:.2f}"

def source_kind(doc):
    ensure(isinstance(doc, dict), "Expected an official-page snapshot object, not third-party history")
    u = urlsplit(doc.get("source", ""))
    ensure(u.scheme == "https" and u.hostname == "www.sportybet.com",
           "Unsupported source URL")
    if u.path == "/ng/m/liveResult":
        return "results"
    if u.path.rstrip("/") == "/ng/m/sport/vFootball/today":
        return "odds"
    raise ValueError("Unsupported source path")

def decode(path):
    raw = path.read_bytes()
    doc = json.loads(raw)
    kind = source_kind(doc)
    obs = doc.get("observations")
    ensure(isinstance(obs, list) and obs, "No observations in snapshot")
    result = []
    keys, slots = set(), set()
    for i, r in enumerate(obs, 1):
        ensure(isinstance(r, dict), f"Row {i}: expected object")
        league, home, away, display_id = (r.get(k) for k in ("league","home","away","display_id"))
        ensure(league in LEAGUES, f"Row {i}: unsupported league")
        ensure(all(isinstance(x, str) and re.fullmatch(r"[A-Z0-9]{2,8}", x)
                   for x in (home,away)) and home != away, f"Row {i}: invalid team labels")
        ensure(isinstance(display_id,str) and re.fullmatch(r"\d+",display_id),
               f"Row {i}: invalid displayed ID")
        day, clock = r.get("date_displayed"), r.get("time_displayed")
        ensure(isinstance(day,str) and isinstance(clock,str) and
               re.fullmatch(r"\d{2}/\d{2}/\d{4}",day) and re.fullmatch(r"\d{2}:\d{2}",clock),
               f"Row {i}: invalid displayed date/time")
        dt = datetime.strptime(day+" "+clock,"%d/%m/%Y %H:%M")
        if kind == "results" and "date_displayed" in doc:
            ensure(day == doc["date_displayed"], f"Row {i}: date disagrees with snapshot")
        key = json.dumps([league,dt.isoformat(timespec="minutes"),display_id,home,away],separators=(",",":"))
        slot = (league,dt,home,away)
        ensure(key not in keys and slot not in slots, f"Row {i}: duplicate event or pairing/time")
        keys.add(key); slots.add(slot)
        hg = ag = over = under = None
        if kind == "results":
            hg,ag = r.get("home_score"),r.get("away_score")
            ensure(type(hg) is int and type(ag) is int and 0<=hg<=99 and 0<=ag<=99,
                   f"Row {i}: invalid full-time result")
            ensure(type(r.get("over_1_5")) is bool and r["over_1_5"]==(hg+ag>=2),
                   f"Row {i}: Over 1.5 label disagrees with score")
        else:
            ensure(r.get("line")==1.5, f"Row {i}: not Over/Under 1.5")
            over,under = r.get("over_odds"),r.get("under_odds")
            ensure(all(type(x) in (int,float) and math.isfinite(x) and x>1
                       for x in (over,under)),f"Row {i}: incomplete/invalid odds")
        result.append((key,dt.isoformat(timespec="minutes"),league,display_id,home,away,hg,ag,over,under))
    return raw,doc,kind,result

@dataclass(frozen=True)
class Event:
    key: str
    time: datetime
    league: str
    display_id: str
    home: str
    away: str
    hg: int
    ag: int

    @property
    def y(self):
        return int(self.hg+self.ag>=2)

def import_all(c, root, inbox):
    names = ("sportybet_vfl_results_*.json", "sportybet_vfl_over15_snapshot_*.json")
    paths = sorted({p for base in (root,inbox) for pat in names for p in base.glob(pat)})
    logs = []
    for p in paths:
        try:
            raw,doc,kind,rows=decode(p)
            sha=hashlib.sha256(raw).hexdigest()
            if c.execute("SELECT 1 FROM snapshots WHERE sha=?",(sha,)).fetchone():
                logs.append(f"Already imported: {p.name}"); continue
            with c:
                c.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)",
                          (sha,p.name,kind,now().isoformat(),raw))
                c.executemany("INSERT INTO rows VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                              [(sha,*r) for r in rows])
            logs.append(f"Imported {p.name}: {len(rows)} rows | SHA256 {sha[:16]}...")
        except (ValueError,TypeError,KeyError,AttributeError,OSError,sqlite3.Error) as e:
            logs.append(f"HELD {p.name}: {e}")
    if not paths:
        logs.append("No matching snapshot files found; put them in the project root or data/vfl/inbox.")
    return logs

def results(c):
    groups=defaultdict(set)
    for row in c.execute("""SELECT r.event_key,r.nominal_time,r.league,r.display_id,
                 r.home,r.away,r.hg,r.ag FROM rows r JOIN snapshots s USING(sha)
                 WHERE s.kind='results'"""):
        key,t,league,id_,h,a,hg,ag = row
        groups[(league,t,h,a)].add((key,id_,hg,ag))
    good,conflicts=[],[]
    for (league,t,h,a),v in groups.items():
        if len(v)!=1:
            conflicts.append(f"{league} {t} {h}-{a}: conflicting result or displayed ID")
            continue
        key,id_,hg,ag=next(iter(v))
        good.append(Event(key,datetime.fromisoformat(t),league,id_,h,a,hg,ag))
    good.sort(key=lambda e:(e.time,e.key))
    return good,conflicts

class History:
    def __init__(self):
        self.l=defaultdict(lambda:[0,0])
        self.t=defaultdict(lambda:[0,0])
        self.h=defaultdict(lambda:[0,0])
    @staticmethod
    def pair(league,h,a):
        return (league,*sorted((h,a)))
    def add(self,e):
        for d,k in ((self.l,e.league),(self.t,(e.league,e.home)),
                    (self.t,(e.league,e.away)),(self.h,self.pair(e.league,e.home,e.away))):
            d[k][0]+=1; d[k][1]+=e.y
    def predict(self,league,h,a):
        n,w=self.l[league]; nh,wh=self.t[league,h]; na,wa=self.t[league,a]
        if n<MIN_LEAGUE or min(nh,na)<MIN_TEAM:
            return None
        p=(w+1)/(n+2)
        hp=(wh+20*p)/(nh+20); ap=(wa+20*p)/(na+20)
        q=(hp+ap)/2
        npair,wpair=self.h[self.pair(league,h,a)]
        z=(wpair+12*q)/(npair+12)
        return (p,q,z)

def metric(items):
    n=len(items)
    if not n: return None,None,None,None
    return (sum(y for p,y in items)/n,sum(p for p,y in items)/n,
            sum((p-y)**2 for p,y in items)/n,
            -sum(y*math.log(p)+(1-y)*math.log1p(-p) for p,y in items)/n)

def backtest(events):
    h=History(); i=0
    scores=defaultdict(list)
    for e in events:
        # Nominal time is never labelled UTC. Embargo prevents same-round leakage.
        while i<len(events) and events[i].time<=e.time-EMBARGO:
            h.add(events[i]); i+=1
        ps=h.predict(e.league,e.home,e.away)
        if ps is None: continue
        for name,p in zip(MODELS,ps):
            scores["All leagues",name].append((p,e.y))
            scores[e.league,name].append((p,e.y))
    return scores

def market_prob(o,u):
    return (1/o)/(1/o+1/u)

def parse_utc(text):
    ensure(isinstance(text,str),"capture timestamp missing")
    dt=datetime.fromisoformat(text.replace("Z","+00:00"))
    ensure(dt.tzinfo is not None,"capture timestamp must include a UTC offset")
    return dt.astimezone(UTC)

def parse_offset(text):
    ensure(isinstance(text,str) and re.fullmatch(r"[+-]\d\d:\d\d",text),"explicit display UTC offset missing")
    hh,mm=int(text[1:3]),int(text[4:6])
    ensure(hh<=14 and mm<60 and (hh<14 or mm==0),"invalid display UTC offset")
    minutes=(hh*60+mm)*(1 if text[0]=="+" else -1)
    return timezone(timedelta(minutes=minutes))

def odds_archive(c,events):
    by_key={e.key:e for e in events}
    # A second result with the same displayed time/team and a different ID is held too.
    by_slot={(e.league,e.time.isoformat(timespec="minutes"),e.home,e.away):e.key for e in events}
    observations=[]; added=0
    for row in c.execute("""SELECT r.event_key,r.nominal_time,r.league,r.display_id,r.home,r.away,
                    r.over_odds,r.under_odds,s.sha,s.raw,s.imported_at_utc
                    FROM rows r JOIN snapshots s USING(sha) WHERE s.kind='odds'
                    ORDER BY s.imported_at_utc,r.event_key""").fetchall():
        key,t,league,id_,h,a,o,u,sha,raw,imported=row
        p=market_prob(o,u)
        reason="Archived only: capture time / display timezone not verified"
        exists=c.execute("SELECT 1 FROM paper WHERE event_key=?",(key,)).fetchone()
        if exists:
            reason="First observation already recorded"
        elif key in by_key or (league,t,h,a) in by_slot:
            reason="Archived only: result already available"
        else:
            doc=json.loads(raw)
            try:
                # These fields must be declared at capture, not retrospectively supplied.
                cap=parse_utc(doc.get("captured_at_utc"))
                tz=parse_offset(doc.get("display_utc_offset"))
                recorded=now()
                kickoff=datetime.fromisoformat(t).replace(tzinfo=tz).astimezone(UTC)
                imported_dt=parse_utc(imported)
                ensure(cap<=imported_dt<=recorded and recorded-cap<=timedelta(minutes=10),
                       "snapshot is stale or capture timestamp inconsistent")
                ensure(recorded<kickoff,"kickoff already reached")
                cutoff=min(recorded,kickoff-EMBARGO).astimezone(tz).replace(tzinfo=None)
                hist=History()
                for ev in events:
                    if ev.time<=cutoff: hist.add(ev)
                ps=hist.predict(league,h,a)
                ensure(ps is not None,"insufficient earlier history")
                with c:
                    c.execute("INSERT INTO paper VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                              (key,sha,recorded.isoformat(),kickoff.isoformat(),VERSION,*ps,p,o,u))
                added+=1; reason="First paper observation recorded (operator-declared capture timezone)"
            except (ValueError,TypeError,OverflowError) as e:
                reason=f"Archived only: {e}"
        observations.append((t,league,h,a,id_,o,u,p,reason))
    return observations,added

def table(headers, rows):
    esc=lambda x:html.escape(str(x))
    return "<div class='scroll'><table><thead><tr>"+''.join(f"<th>{esc(x)}</th>" for x in headers)+"</tr></thead><tbody>"+''.join(
        "<tr>"+''.join(f"<td>{esc(x)}</td>" for x in row)+"</tr>" for row in rows)+"</tbody></table></div>"

def graded_results(c, events):
    """Never grade from a pre-kickoff import or a held/conflicting result."""
    good={e.key:e for e in events}
    grades={}
    for key,kick in c.execute("SELECT event_key,kickoff_utc FROM paper"):
        if key not in good:
            continue
        kickoff=parse_utc(kick)
        if now()<kickoff:
            continue
        imported=c.execute("""SELECT s.imported_at_utc FROM rows r JOIN snapshots s USING(sha)
                            WHERE r.event_key=? AND s.kind='results'""",(key,)).fetchall()
        if any(parse_utc(t)>kickoff for (t,) in imported):
            grades[key]=good[key]
    return grades

def render(c,events,conflicts,scores,archive,logs,added):
    n=len(events); wins=sum(e.y for e in events)
    historic=[]
    for league in LEAGUES:
        es=[e for e in events if e.league==league]
        historic.append((league,len(es),sum(e.y for e in es),percent(sum(e.y for e in es)/len(es) if es else None),
                         f"{sum(e.hg+e.ag for e in es)/len(es):.2f}" if es else "N/A"))
    evaluation=[]
    for group in ("All leagues",*LEAGUES):
        for model in MODELS:
            items=scores[group,model]
            actual,mean,brier,loss=metric(items)
            evaluation.append((group,model,len(items),percent(actual),percent(mean),
                               f"{brier:.6f}" if brier is not None else "N/A",
                               f"{loss:.6f}" if loss is not None else "N/A"))
    odds=[(t,league,f"{h} - {a}",id_,price(o),price(u),percent(p),reason)
          for t,league,h,a,id_,o,u,p,reason in archive]
    good=graded_results(c,events)
    journal=[]; graded=0
    for key,rec,kick,lp,tp,hp,mp in c.execute("""SELECT event_key,recorded_at_utc,kickoff_utc,
            league_p,team_p,h2h_p,market_p FROM paper ORDER BY recorded_at_utc"""):
        league,t,id_,h,a=json.loads(key)
        e=good.get(key);graded+=int(e is not None)
        journal.append((f"{h} - {a}",league,kick,rec,percent(lp),percent(tp),percent(hp),percent(mp),
                        f"{e.hg}-{e.ag}; source-reported" if e else "Pending / held"))
    # Separate the live paper scores from retrospective metrics.
    perf=[]
    for i,name in enumerate((*MODELS,"Market de-vig")):
        items=[]
        for key,*ps in c.execute("SELECT event_key,league_p,team_p,h2h_p,market_p FROM paper"):
            if key in good:items.append((ps[i],good[key].y))
        a,m,b,l=metric(items)
        perf.append((name,len(items),percent(a),percent(m),f"{b:.6f}" if b is not None else "N/A",f"{l:.6f}" if l is not None else "N/A"))
    e=html.escape
    start=events[0].time.date().isoformat() if events else "N/A"
    end=events[-1].time.date().isoformat() if events else "N/A"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VFL Research</title>
<style>body{{margin:0;background:#f3f5f6;color:#122b2a;font:15px system-ui,sans-serif}}main{{max-width:1280px;margin:auto;padding:28px 20px}}h1{{margin:0}}h2{{margin-top:0;font-size:19px}}p{{line-height:1.5}}section{{background:white;border:1px solid #dce4e1;border-radius:12px;padding:20px;margin:18px 0}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}}.card{{background:#e1f4eb;padding:15px;border-radius:9px}}.val{{font-size:29px;font-weight:700;margin-top:8px}}.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse;text-align:left;font-size:13px}}th,td{{padding:10px 12px;border-bottom:1px solid #e5ebe8;white-space:nowrap}}th{{background:#eff4f1}}.note{{color:#526461}}pre{{white-space:pre-wrap;word-break:break-word}}</style></head><body><main>
<h1>VFootball Intelligence</h1><p class="note">SportyBet Nigeria | offline paper research | {VERSION} | refreshed {e(now().isoformat())}</p>
<div class="cards"><div class="card">Historical scores<div class="val">{n}</div></div><div class="card">Observed O1.5 rate<div class="val">{percent(wins/n if n else None)}</div></div><div class="card">Odds observations<div class="val">{len(archive)}</div></div><div class="card">Paper / graded<div class="val">{len(journal)} / {graded}</div></div></div>
<section><h2>Source evidence</h2><p>Displayed historical dates: {start} to {end}. Display IDs repeat; event identity also requires league, date/time and teams. Times are source-displayed, not assumed UTC. Conflicts are excluded. A single provider's reported result is not independent verification.</p>{table(("League","Matches","Over 1.5","Rate","Goals / match"),historic)}</section>
<section><h2>Chronological model comparison</h2><p>Same eligible matches, prior observations only, 60-minute embargo, minimum {MIN_LEAGUE} league and {MIN_TEAM} matches per team. Fixed shrinkage, no tuning on this run. Lower Brier and log loss are better. This is exploratory retrospective evidence, not a validated forecast or profitability claim.</p>{table(("Competition","Model","Scored","Actual","Mean P","Brier","Log loss"),evaluation)}</section>
<section><h2>Archived market observations</h2><p>Prices are historical snapshot observations, not live odds or picks. Market probability removes the margin proportionally. An old snapshot cannot be backfilled as a prospective prediction.</p>{table(("Displayed time","League","Fixture","ID","Over","Under","Market P","Status"),odds)}</section>
<section><h2>Prospective paper journal</h2><p>New observations this run: {added}. Immutable first records require a declared UTC capture time, declared source display offset, recent capture, future kickoff and sufficient history. Grades require exact event identity and a matching source-reported result imported after kickoff. Conflicts and missing results remain held.</p>{table(("Fixture","League","Kickoff UTC","Recorded UTC","League","Team","H2H","Market","Result"),journal)}<h3>Paper performance</h3>{table(("Model","Graded","Actual","Mean P","Brier","Log loss"),perf)}</section>
<section><h2>Import audit</h2><pre>{e(chr(10).join(logs+conflicts) or "No import messages.")}</pre></section></main></body></html>"""

def serve(path,port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlsplit(self.path).path!="/":
                self.send_error(404);return
            payload=path.read_bytes()
            self.send_response(200);self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(payload)))
            self.end_headers();self.wfile.write(payload)
    print(f"Research dashboard: http://127.0.0.1:{port}/  (Ctrl+C to stop)")
    with ThreadingHTTPServer(("127.0.0.1",port),Handler) as server:
        try:server.serve_forever()
        except KeyboardInterrupt:pass

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root",type=Path,default=Path(__file__).resolve().parent)
    ap.add_argument("--serve",action="store_true")
    ap.add_argument("--port",type=int,default=8771)
    a=ap.parse_args()
    root=a.root.resolve(); data=root/"data"/"vfl"; inbox=data/"inbox"
    inbox.mkdir(parents=True,exist_ok=True)
    db=data/"vfl_research.sqlite3"; report=data/"vfl_research_report.html"
    with sqlite3.connect(db) as c:
        c.execute("PRAGMA foreign_keys=ON");c.executescript(SCHEMA)
        logs=import_all(c,root,inbox);events,conflicts=results(c)
        scores=backtest(events);archive,added=odds_archive(c,events)
        report.write_text(render(c,events,conflicts,scores,archive,logs,added),encoding="utf-8")
        print("VFOOTBALL | offline paper research")
        print(*logs,sep="\n")
        print(f"RESULTS: {len(events)} | O1.5: {sum(e.y for e in events)} | "
              f"Rate: {percent(sum(e.y for e in events)/len(events) if events else None)}")
        print(f"Result conflicts: {len(conflicts)} | Odds observations: {len(archive)} | New paper records: {added}")
        for name in MODELS:
            items=scores["All leagues",name];_,_,b,l=metric(items)
            if items: print(f"{name:18s} N={len(items)} Brier={b:.6f} LogLoss={l:.6f}")
        print("Report:",report)
        print("Database:",db)
    if a.serve:serve(report,a.port)
    return 0

if __name__=="__main__":
    sys.exit(main())
