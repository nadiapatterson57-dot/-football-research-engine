"""SportyBet Realnaps API-only VFootball collection and paper research.
No browser collection, booking, or staking. Keep product history separate.
"""
from __future__ import annotations

import argparse
import html
from collections import defaultdict, Counter
from itertools import groupby
import getpass
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE="https://virtual-games.realnaps.com/api/v1"
USER_AGENT="LocalVFootballResearch/1.0"
ENDPOINTS={"competitions":"data/competitions", "fixtures":"data/fixtures", "results":"data/results"}
UTC=timezone.utc
MAX_BYTES=24*1024*1024
SCHEMA="""
CREATE TABLE IF NOT EXISTS payloads(
 sha256 TEXT PRIMARY KEY, raw_json BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS polls(
 id INTEGER PRIMARY KEY, endpoint TEXT NOT NULL, requested_at_utc TEXT NOT NULL,
 received_at_utc TEXT NOT NULL, params_json TEXT NOT NULL,
 sha256 TEXT NOT NULL REFERENCES payloads(sha256), row_count INTEGER,
 quota_remaining INTEGER, quota_limit INTEGER, rate_remaining INTEGER);
CREATE INDEX IF NOT EXISTS polls_endpoint_time ON polls(endpoint,received_at_utc);
"""

class FeedStop(Exception):
    pass

class RefuseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the developer's key to a redirected URL.
        return None

def now():
    return datetime.now(UTC)

def positive_int(x):
    try:
        n=int(x)
        return n if n>=0 else None
    except (TypeError,ValueError):
        return None

def counts(doc, endpoint):
    if isinstance(doc,list):
        return doc
    if not isinstance(doc,dict):
        return None
    data=doc.get("data")
    if isinstance(data,list):
        return data
    if isinstance(data,dict):
        for k in (endpoint,"items","matches","events","rows","data"):
            if isinstance(data.get(k),list):
                return data[k]
    if isinstance(doc.get(endpoint),list):
        return doc[endpoint]
    return None

def safe_sample(value, depth=0):
    """Only public feed evidence; do not print any authentication-like fields."""
    if depth>9:
        return "<nested>"
    if isinstance(value,dict):
        return {str(k):safe_sample(v,depth+1) for k,v in value.items()
                if not any(x in str(k).lower().replace("-","_") for x in
                           ("api_key","apikey","authorization","password","secret","token","credential","cookie"))}
    if isinstance(value,list):
        return [safe_sample(v,depth+1) for v in value[:50]]
    if isinstance(value,str):
        return value[:500]
    return value

class Client:
    def __init__(self,key):
        self.key=key
        self.opener=build_opener(RefuseRedirect())
        self.remaining=None
        self.limit=None
        self.rate_remaining=None
    def get(self,endpoint,params):
        if self.remaining==0:
            raise FeedStop("Daily API quota exhausted. Stop until the provider resets it at 00:00 UTC.")
        if self.rate_remaining==0:
            raise FeedStop("API per-minute limit reached. Stop and respect the documented rate limit.")
        if endpoint not in ENDPOINTS:
            raise FeedStop("Unapproved endpoint.")
        url=BASE+"/"+ENDPOINTS[endpoint]
        if params:
            url+="?"+urlencode(params)
        req=Request(url,headers={"Accept":"application/json","x-api-key":self.key,
                                 "User-Agent":USER_AGENT},method="GET")
        requested=now()
        try:
            with self.opener.open(req,timeout=30) as res:
                header=res.headers
                self.remaining=positive_int(header.get("X-Quota-Remaining"))
                self.limit=positive_int(header.get("X-Quota-Limit"))
                self.rate_remaining=positive_int(header.get("X-RateLimit-Remaining"))
                raw=res.read(MAX_BYTES+1)
        except HTTPError as exc:
            # No response body, URL, or credentials are printed.
            code=exc.code
            if code in (401,403):
                raise FeedStop(f"HTTP {code}: API access denied; check key and plan. No automatic retry.") from None
            if code==429:
                retry=positive_int(exc.headers.get("Retry-After")) if exc.headers else None
                raise FeedStop(f"HTTP 429: quota/rate limited. Stop; retry-after seconds: {retry if retry is not None else 'not provided'}.") from None
            raise FeedStop(f"HTTP {code}: API request failed; no automatic retry.") from None
        except (URLError,TimeoutError,OSError):
            raise FeedStop("Network connection failed. No automatic retry.") from None
        if len(raw)>MAX_BYTES:
            raise FeedStop("Response too large; request a smaller documented page size.")
        try:
            doc=json.loads(raw)
        except (ValueError,UnicodeError):
            raise FeedStop("The API did not return valid JSON.") from None
        if isinstance(doc,dict) and doc.get("success") is False:
            raise FeedStop("The API reported an unsuccessful response. Check your dashboard/key.")
        if not isinstance(doc,(dict,list)):
            raise FeedStop("Unexpected response type; no data imported.")
        return requested,now(),raw,doc


MARKER = "sportybet-virtual_games-scheduled_football-england_league"
LAGOS = timezone(timedelta(hours=1))
RESEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS rn_matches(
 id TEXT PRIMARY KEY, round_id TEXT NOT NULL, kickoff TEXT NOT NULL,
 home TEXT NOT NULL, away TEXT NOT NULL, hg INTEGER, ag INTEGER,
 result_received TEXT, conflict INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS rn_matches_kick ON rn_matches(kickoff);
CREATE TABLE IF NOT EXISTS rn_odds(
 id TEXT PRIMARY KEY REFERENCES rn_matches(id), captured TEXT NOT NULL,
 over REAL NOT NULL, under REAL NOT NULL);
CREATE TABLE IF NOT EXISTS rn_paper(
 id TEXT PRIMARY KEY REFERENCES rn_matches(id), recorded TEXT NOT NULL,
 league REAL NOT NULL, team REAL NOT NULL, h2h REAL NOT NULL,
 market REAL NOT NULL, over REAL NOT NULL, under REAL NOT NULL);
CREATE TABLE IF NOT EXISTS rn_state(k TEXT PRIMARY KEY,v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rn_imported(poll_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS rn_holds(
 poll_id INTEGER NOT NULL, id TEXT NOT NULL, reason TEXT NOT NULL,
 PRIMARY KEY(poll_id,id,reason));
"""

def parse_time(s):
    v=datetime.fromisoformat(s.replace("Z","+00:00"))
    if v.tzinfo is None: raise ValueError("missing UTC offset")
    return v.astimezone(UTC)

def valid_price(x):
    return isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x) and 1<x<1001

def parse_record(row):
    """Accept only the demonstrated exact competition and score/odds schema."""
    if row["competition"]["marker"]!=MARKER or row["competition"]["provider"]!="sportybet":
        raise ValueError("different competition")
    ident=row["id"]; rnd=row["round_id"]
    t=parse_time(row["kickoff"]["utc"])
    h=row["home"]["code"]; a=row["away"]["code"]
    if not all(isinstance(x,str) and x.strip() for x in (ident,rnd,h,a)) or h==a:
        raise ValueError("missing identity")
    status=row["status"]
    score=None
    if status=="settled":
        result=row["result"]
        hg=result["full_time"]["home"]; ag=result["full_time"]["away"]
        if any(type(n) is not int or not 0<=n<=30 for n in (hg,ag)):
            raise ValueError("invalid final score")
        if result.get("total_goals")!=hg+ag:
            raise ValueError("total goals conflict")
        score=(hg,ag)
    elif status!="scheduled" or row.get("result") is not None:
        raise ValueError("unsupported status")
    g=(row.get("odds") or {}).get("goals") or {}
    over=g.get("over_1_5"); under=g.get("under_1_5")
    prices=(float(over),float(under)) if valid_price(over) and valid_price(under) else None
    return ident,rnd,t,h,a,status,score,prices

class Store:
    def __init__(self, root):
        self.root=root/"data"/"realnaps"
        self.root.mkdir(parents=True,exist_ok=True)
        self.db=self.root/"realnaps_feed.sqlite3"
        self.c=sqlite3.connect(self.db,timeout=30)
        self.c.execute("PRAGMA foreign_keys=ON")
        self.c.executescript(SCHEMA+RESEARCH_SCHEMA)
        self.import_old()
    def get(self,k,default=None):
        r=self.c.execute("SELECT v FROM rn_state WHERE k=?",(k,)).fetchone()
        return r[0] if r else default
    def put(self,k,v):
        self.c.execute("INSERT OR REPLACE INTO rn_state VALUES(?,?)",(k,str(v)))
    def hold(self,pid,ident,reason):
        self.c.execute("INSERT OR IGNORE INTO rn_holds VALUES(?,?,?)",(pid,ident,reason))
    def ingest(self,pid,endpoint,doc,received):
        records=counts(doc,endpoint)
        if endpoint not in ("fixtures","results") or records is None:
            self.c.execute("INSERT OR IGNORE INTO rn_imported VALUES(?)",(pid,))
            return
        captured=parse_time(received)
        for r in records:
            ident=str(r.get("id","?")) if isinstance(r,dict) else "?"
            try:
                ident,rnd,t,h,a,status,score,prices=parse_record(r)
                if endpoint=="results" and status!="settled":
                    raise ValueError("results endpoint not settled")
                if endpoint=="fixtures" and status!="scheduled":
                    raise ValueError("fixtures endpoint not scheduled")
                if status=="settled" and t>=captured:
                    raise ValueError("reported result before kickoff")
            except (KeyError,TypeError,ValueError,AttributeError,OverflowError):
                self.hold(pid,ident,"unrecognized identity, schema, status or score")
                continue
            kick=t.isoformat()
            current=self.c.execute("SELECT round_id,kickoff,home,away,hg,ag,conflict FROM rn_matches WHERE id=?",(ident,)).fetchone()
            if current is None:
                self.c.execute("INSERT INTO rn_matches(id,round_id,kickoff,home,away) VALUES(?,?,?,?,?)",(ident,rnd,kick,h,a))
            elif current[:4]!=(rnd,kick,h,a) or (score and current[4] is not None and current[4:6]!=score):
                self.c.execute("UPDATE rn_matches SET conflict=1 WHERE id=?",(ident,))
                self.hold(pid,ident,"fixture identity or final score changed")
                continue
            elif current[6]:
                continue
            if score:
                self.c.execute("UPDATE rn_matches SET hg=?,ag=?,result_received=? WHERE id=? AND hg IS NULL",(*score,received,ident))
            elif prices and t>captured:
                self.c.execute("""INSERT INTO rn_odds(id,captured,over,under) VALUES(?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET captured=excluded.captured,over=excluded.over,under=excluded.under
                    WHERE excluded.captured>rn_odds.captured""",(ident,received,*prices))
        self.c.execute("INSERT OR IGNORE INTO rn_imported VALUES(?)",(pid,))
    def import_old(self):
        # No historical paper backfill; only normalize source observations.
        previous=self.c.execute("""SELECT p.id,p.endpoint,p.received_at_utc,b.raw_json FROM polls p
            JOIN payloads b ON b.sha256=p.sha256 LEFT JOIN rn_imported i ON i.poll_id=p.id
            WHERE i.poll_id IS NULL ORDER BY p.id""").fetchall()
        for pid,ep,received,raw in previous:
            with self.c:
                self.ingest(pid,ep,json.loads(raw),received)
        if previous: print("Existing captured API responses imported:",len(previous),flush=True)
    def save(self,endpoint,params,reply,client,live=False):
        requested,received,raw,doc=reply
        records=counts(doc,endpoint)
        sha=hashlib.sha256(raw).hexdigest()
        with self.c:
            self.c.execute("INSERT OR IGNORE INTO payloads VALUES(?,?)",(sha,raw))
            pid=self.c.execute("""INSERT INTO polls(endpoint,requested_at_utc,received_at_utc,params_json,
                sha256,row_count,quota_remaining,quota_limit,rate_remaining) VALUES(?,?,?,?,?,?,?,?,?)""",
                (endpoint,requested.isoformat(),received.isoformat(),json.dumps(params,sort_keys=True),sha,
                len(records) if records is not None else None,client.remaining,client.limit,client.rate_remaining)).lastrowid
            self.ingest(pid,endpoint,doc,received.isoformat())
        if live:
            dst=self.root/f"latest_{endpoint}.json"
            tmp=dst.with_suffix(".tmp"); tmp.write_bytes(raw); tmp.replace(dst)
        return records, doc.get("meta",{}) if isinstance(doc,dict) else {}, received

class History:
    def __init__(self):
        self.total=[0,0]; self.teams=defaultdict(lambda:[0,0]); self.pairs=defaultdict(lambda:[0,0])
    def add(self,h,a,y):
        for v in (self.total,self.teams[h],self.teams[a],self.pairs[tuple(sorted((h,a)))]):
            v[0]+=1; v[1]+=y
    def predict(self,h,a):
        n,s=self.total; nh,sh=self.teams[h]; na,sa=self.teams[a]
        if n<500 or min(nh,na)<20: return None
        p=(s+1)/(n+2)
        ph=(sh+100*p)/(nh+100); pa=(sa+100*p)/(na+100)
        t=(ph+pa)/2
        np,sp=self.pairs[tuple(sorted((h,a)))]
        hh=(sp+100*t)/(np+100)
        return p,t,hh

def result_rows(store):
    return store.c.execute("""SELECT kickoff,home,away,hg+ag>=2,result_received
        FROM rn_matches WHERE hg IS NOT NULL AND conflict=0 ORDER BY kickoff,id""").fetchall()

def paper_and_report(store, live_ids, capture):
    # Today's UTC results deliberately excluded from training; no same-day leakage.
    current=now(); cutoff=current.replace(hour=0,minute=0,second=0,microsecond=0).isoformat()
    hist=History()
    rows=result_rows(store)
    for t,h,a,y,received in rows:
        if t<cutoff and received<=current.isoformat(): hist.add(h,a,y)
    recent_floor=current-timedelta(minutes=5)
    new=0; preview=[]
    for ident in sorted(live_ids):
        r=store.c.execute("""SELECT m.kickoff,m.home,m.away,o.captured,o.over,o.under
          FROM rn_matches m JOIN rn_odds o ON o.id=m.id WHERE m.id=? AND m.conflict=0 AND m.hg IS NULL""",(ident,)).fetchone()
        if not r: continue
        kick,h,a,stamp,over,under=r
        if not (parse_time(kick)>current and recent_floor<=parse_time(stamp)<=current and stamp==capture):
            continue
        probs=hist.predict(h,a)
        if probs is None: continue
        market=(1/over)/(1/over+1/under)
        with store.c:
            new+=store.c.execute("INSERT OR IGNORE INTO rn_paper VALUES(?,?,?,?,?,?,?,?)",
                (ident,current.isoformat(),*probs,market,over,under)).rowcount
        preview.append((kick,h,a,over,under,*probs,market))
    # Retrospective prior-day test, explicitly not prospective proof.
    ev=History(); metrics=[[0,0.,0.,0.] for _ in range(3)]
    for day,batch in groupby(rows,key=lambda x:x[0][:10]):
        batch=list(batch)
        for t,h,a,y,received in batch:
            p=ev.predict(h,a)
            if p is None: continue
            for v,q in zip(metrics,p):
                v[0]+=1; v[1]+=y; v[2]+=(q-y)**2; v[3]-=math.log(q if y else 1-q)
        for t,h,a,y,received in batch: ev.add(h,a,y)
    def scores(v):
        n,s,b,l=v
        return dict(n=n,actual=s/n if n else None,brier=b/n if n else None,log_loss=l/n if n else None)
    paper_metrics=[[0,0.,0.,0.] for _ in range(4)]
    for y,*ps in store.c.execute("""SELECT m.hg+m.ag>=2,p.league,p.team,p.h2h,p.market
        FROM rn_paper p JOIN rn_matches m ON m.id=p.id
        WHERE m.hg IS NOT NULL AND m.conflict=0 AND p.recorded<m.kickoff AND m.result_received>m.kickoff"""):
        for v,q in zip(paper_metrics,ps):
            v[0]+=1;v[1]+=y;v[2]+=(q-y)**2;v[3]-=math.log(q if y else 1-q)
    report={"updated_utc":current.isoformat(),"competition":MARKER,
            "source_scope":"Realnaps SportyBet England scheduled virtual football; not cross-linked to earlier VFL data.",
            "settled_matches":len(rows),"over15_rate":sum(x[3] for x in rows)/len(rows) if rows else None,
            "earliest":rows[0][0] if rows else None,"latest":rows[-1][0] if rows else None,
            "conflicts":store.c.execute("SELECT COUNT(*) FROM rn_matches WHERE conflict=1").fetchone()[0],
            "retrospective":{k:scores(v) for k,v in zip(("league","team","h2h"),metrics)},
            "paper_total":store.c.execute("SELECT COUNT(*) FROM rn_paper").fetchone()[0],
            "paper_performance":{k:scores(v) for k,v in zip(("league","team","h2h","market"),paper_metrics)},
            "fresh_forecasts":len(preview),"new_paper":new,
            "backfill_day":store.get("backfill_day"),"backfill_page":store.get("backfill_page"),
            "backfill_status":store.get("backfill_status","not started")}
    report["preview"]=[dict(zip(("kickoff","home","away","over","under","league","team","h2h","market"),r)) for r in sorted(preview)]
    def write(name,body):
        dst=store.root/name; tmp=dst.with_suffix(".tmp")
        tmp.write_text(body,encoding="utf-8");tmp.replace(dst)
    write("research_report.json",json.dumps(report,indent=2))
    esc=lambda s:html.escape(str(s))
    pct=lambda x:f"{100*x:.2f}%" if x is not None else "N/A"
    def table(headers,items):
        return "<table><thead><tr>"+ "".join("<th>"+esc(x)+"</th>" for x in headers)+"</tr></thead><tbody>"+ "".join("<tr>"+"".join("<td>"+esc(x)+"</td>" for x in row)+"</tr>" for row in items)+"</tbody></table>"
    def met(m):
        return [(k,v["n"],pct(v["actual"]),f'{v["brier"]:.6f}' if v["n"] else "N/A",
            f'{v["log_loss"]:.6f}' if v["n"] else "N/A") for k,v in m.items()]
    html_body="""<!doctype html><html lang="en"><meta charset="utf-8"><meta http-equiv="refresh" content="60"><meta name="viewport" content="width=device-width">
    <title>Realnaps VFootball Research</title><style>body{font:15px system-ui;background:#f2f5f5;color:#172b2b;margin:32px auto;max-width:1150px;padding:0 20px}h1,h2{color:#153c32}section{background:white;border:1px solid #dbe5e2;border-radius:12px;padding:18px;margin:16px 0;overflow:auto}table{border-collapse:collapse;width:100%;font-size:14px}td,th{padding:10px;text-align:left;border-bottom:1px solid #e2e8e6}th{background:#e9f4ef}small{color:#53665f}</style>
    <h1>Realnaps VFootball Research</h1><p>SportyBet England scheduled virtual football · paper research only · no automated bets.</p>"""
    html_body+=f"<section><h2>{len(rows):,} settled matches</h2><p>Observed O1.5: {pct(report['over15_rate'])} · Paper records: {report['paper_total']} · Fresh forecasts: {len(preview)} · Held ID conflicts: {report['conflicts']}</p><small>Updated {esc(report['updated_utc'])} · Backfill: {esc(report['backfill_status'])} {esc(report['backfill_day'])} page {esc(report['backfill_page'])}</small></section>"
    html_body+="<section><h2>Upcoming experimental probabilities</h2><p>Only fresh pre-kickoff prices and sufficient prior-day team history. Market is margin-removed; not a guarantee. Displays current snapshot, not an instruction to bet.</p>"
    html_body+=table(("Kickoff WAT","Fixture","O1.5 price","U1.5 price","League","Team","H2H","Market"),
        [(parse_time(k).astimezone(LAGOS).strftime("%d %b %H:%M:%S"),h+" vs "+a,o,u,*map(pct,(pl,pt,ph,pm))) for k,h,a,o,u,pl,pt,ph,pm in sorted(preview)]) if preview else "<p>No eligible fresh fixtures.</p>"
    html_body+="</section><section><h2>Retrospective prior-day model comparison</h2><p>Historical scores reported by Realnaps; earlier-day matches only. No verified historical capture-time odds evaluation.</p>"+table(("Model","Scored","Actual O1.5","Brier","Log loss"),met(report["retrospective"]))+"</section>"
    html_body+="<section><h2>Prospective paper performance</h2><p>Immutable first estimates. Grades use matching source-reported results, not independent verification.</p>"+table(("Model","Graded","Actual O1.5","Brier","Log loss"),met(report["paper_performance"]))+"</section></html>"
    write("research_report.html",html_body)
    print(f"RESEARCH | settled unique {len(rows):,} | O1.5 {pct(report['over15_rate'])} | fresh modelled {len(preview)} | paper {report['paper_total']} | new {new}",flush=True)
    print("Report:",store.root/"research_report.html",flush=True)

def request(client,store,endpoint,params,live=False):
    # Avoid burst requests and honor all previously observed quota headers.
    if client.rate_remaining==0:
        print("Per-minute allowance reached; waiting 65 seconds.",flush=True)
        time.sleep(65); client.rate_remaining=None
    time.sleep(2)
    return store.save(endpoint,params,client.get(endpoint,params),client,live)

def same_date(t,day):
    return t.date().isoformat()==day or t.astimezone(LAGOS).date().isoformat()==day

def history_step(client,store,days):
    status=store.get("backfill_status","")
    if status.startswith("HELD") or status=="requested window complete": return False
    day=store.get("backfill_day") or (now().date()-timedelta(days=1)).isoformat()
    start=store.get("backfill_start") or (now().date()-timedelta(days=days)).isoformat()
    page=int(store.get("backfill_page","1"))
    with store.c:
        store.put("backfill_start",start);store.put("backfill_day",day);store.put("backfill_page",page)
    if day<start:
        with store.c: store.put("backfill_status","requested window complete")
        return False
    records,meta,received=request(client,store,"results",{"provider":"sportybet","marker":MARKER,"date_from":day,"date_to":day,"limit":200,"page":page})
    try:
        if records is None or not isinstance(meta,dict): raise ValueError()
        if any(not same_date(parse_record(r)[2],day) for r in records): raise ValueError()
        if positive_int(meta.get("page")) not in (None,page): raise ValueError()
        if records and positive_int(meta.get("last_page")) is None: raise ValueError()
        last=positive_int(meta.get("last_page")) or 0
        if not records and page<=last: raise ValueError()
    except (ValueError,KeyError,TypeError,AttributeError,OverflowError):
        with store.c: store.put("backfill_status","HELD: date filters or pagination not verified; live updates continue")
        print("Historical pagination held: returned date/page did not match the request.",flush=True)
        return False
    with store.c:
        store.put("backfill_status","running")
        if page>=last or not records:
            store.put("backfill_day",(datetime.fromisoformat(day).date()-timedelta(days=1)).isoformat())
            store.put("backfill_page",1)
        else:
            store.put("backfill_page",page+1)
    print(f"HISTORY | {day} page {page}/{last} | rows {len(records)} | quota {client.remaining}",flush=True)
    return True

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--watch",action="store_true",help="Continuous collection, quota-aware")
    ap.add_argument("--root",type=Path,default=Path(__file__).resolve().parent)
    ap.add_argument("--history-days",type=int,default=120)
    ap.add_argument("--interval",type=int,default=180)
    args=ap.parse_args()
    if not 1<=args.history_days<=730 or args.interval<60:
        ap.error("history-days 1–730 and interval at least 60 seconds")
    key=(os.environ.get("REALNAPS_API_KEY") or getpass.getpass("Realnaps API key (hidden): ")).strip()
    if not key or "\n" in key or "\r" in key: return 1
    client=Client(key); store=Store(args.root.resolve())
    print("REALNAPS V2 | separate SportyBet England research | no browser capture",flush=True)
    quota_day=now().date()
    try:
        while True:
            if now().date()!=quota_day:
                client.remaining=None;client.rate_remaining=None;quota_day=now().date()
            if client.remaining is not None and client.remaining<2:
                if not args.watch: break
                reset=(now()+timedelta(days=1)).replace(hour=0,minute=0,second=5,microsecond=0)
                print("Daily quota almost exhausted. Waiting until 00:00 UTC.",flush=True)
                time.sleep(max(1,(reset-now()).total_seconds()));continue
            day=now().astimezone(LAGOS).date()
            params={"provider":"sportybet","marker":MARKER,"limit":200,"page":1}
            fixtures,meta,capture=request(client,store,"fixtures",{**params,"date_from":day.isoformat(),"date_to":(day+timedelta(days=1)).isoformat()},True)
            if fixtures is None: raise FeedStop("Unrecognized fixture response.")
            live=set(); stale=0
            for r in fixtures:
                try:
                    ident,rnd,t,h,a,status,score,prices=parse_record(r)
                    if status=="scheduled" and prices and t>now(): live.add(ident)
                    elif t<=now(): stale+=1
                except (ValueError,KeyError,TypeError,AttributeError,OverflowError): continue
            print(f"FIXTURES | rows {len(fixtures)} | fresh future with complete O/U 1.5 {len(live)} | past kickoff {stale} | quota {client.remaining}",flush=True)
            results,meta,received=request(client,store,"results",params,True)
            if results is None: raise FeedStop("Unrecognized result response.")
            print(f"RESULTS | recent rows {len(results)} | quota {client.remaining}",flush=True)
            paper_and_report(store,live,capture.isoformat())
            # Keep a live request reserve; bounded history work per cycle.
            used=0
            for _ in range(2):
                if client.remaining is None or client.remaining<12: break
                if not history_step(client,store,args.history_days): break
                used+=1
            if not args.watch:
                print("One cycle complete. Use --watch for continuous collection.",flush=True);break
            if client.remaining is None:
                print("Quota headers unavailable; automated polling paused.",flush=True);break
            seconds=(now().replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)-now()).total_seconds()
            expected=2+used
            delay=max(args.interval,math.ceil(seconds/max(1,client.remaining//expected)))
            print(f"Next cycle in {delay}s (quota-aware). Ctrl+C stops; restart resumes historical pages.",flush=True)
            time.sleep(delay)
        return 0
    except FeedStop as e:
        print("COLLECTOR STOPPED:",e,flush=True);return 1
    except KeyboardInterrupt:
        print("\nStopped. All completed database transactions retained.",flush=True);return 0
    finally:
        store.c.close()

if __name__=="__main__":
    sys.exit(main())
