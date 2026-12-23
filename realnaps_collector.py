"""Realnaps authenticated API-only collector for private VFootball research.

Usage: python realnaps_collector.py --watch
No browser, no third-party scraping, no bookmaker login or bets.
Requires an authorized Realnaps data API key and adheres to returned quotas.
Stores this provider's raw observations independently of other football data.
The competition and market schema must be validated before modelling.
"""
from __future__ import annotations

import argparse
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

class Archive:
    def __init__(self,root):
        self.root=root/"data"/"realnaps"
        self.root.mkdir(parents=True,exist_ok=True)
        self.db=self.root/"realnaps_feed.sqlite3"
        self.c=sqlite3.connect(self.db,timeout=15)
        self.c.execute("PRAGMA foreign_keys=ON")
        self.c.executescript(SCHEMA)
    def close(self):
        self.c.close()
    def save(self,endpoint,params,reply,client):
        requested,received,raw,doc=reply
        records=counts(doc,endpoint)
        sha=hashlib.sha256(raw).hexdigest()
        n=len(records) if records is not None else None
        with self.c:
            self.c.execute("INSERT OR IGNORE INTO payloads VALUES(?,?)",(sha,raw))
            self.c.execute("""INSERT INTO polls(endpoint,requested_at_utc,received_at_utc,params_json,
                         sha256,row_count,quota_remaining,quota_limit,rate_remaining)
                         VALUES(?,?,?,?,?,?,?,?,?)""",
                         (endpoint,requested.isoformat(),received.isoformat(),json.dumps(params,sort_keys=True),
                          sha,n,client.remaining,client.limit,client.rate_remaining))
        path=self.root/f"latest_{endpoint}.json"
        temp=path.with_suffix(".tmp")
        temp.write_bytes(raw)
        temp.replace(path)
        meta=doc.get("meta",{}) if isinstance(doc,dict) else {}
        if not isinstance(meta,dict):meta={}
        print(f"{endpoint.upper():12} | rows {n if n is not None else 'schema not recognized'} | "
              f"quota remaining {client.remaining if client.remaining is not None else 'unknown'}",flush=True)
        if positive_int(meta.get("last_page")) not in (None,0,1):
            print(f"  First page only; API reports {meta['last_page']} pages. Raw capture is partial.",flush=True)
        summary={"endpoint":endpoint,"captured_at_utc":received.isoformat(),
                 "count":n,"quota_remaining":client.remaining,"quota_limit":client.limit,
                 "pagination":safe_sample(meta),
                 "top_level_keys":list(doc.keys()) if isinstance(doc,dict) else [],
                 "first_row":safe_sample(records[0]) if records else None}
        if endpoint=="competitions" and records:
            summary["competitions"]=[safe_sample(x) for x in records[:100]]
        elif records is None:
            summary["schema_preview"]=safe_sample(doc)
        return summary
    def report(self, summaries):
        p=self.root/"feed_report.json"
        tmp=p.with_suffix(".tmp")
        report={"status":"raw provider evidence only; no VFL identity or market mapping validated",
                "updated_at_utc":now().isoformat(),"endpoints":summaries}
        tmp.write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
        tmp.replace(p)
        return p

def next_interval(seconds,remaining,at=None):
    if remaining is None:
        return None
    if remaining<2:
        return None
    at=at or now()
    reset=(at+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
    # Two requests per cycle. Space them across the remaining UTC day.
    return max(seconds,math.ceil((reset-at).total_seconds()/max(1,remaining//2)))

def query(client,archive,endpoint,params):
    return archive.save(endpoint,params,client.get(endpoint,params),client)

def display_first(summary):
    if summary is None:
        return
    if summary["endpoint"]=="competitions":
        print("COMPETITIONS sample (verify the exact VFootball product):")
        item=summary.get("competitions") or summary.get("schema_preview") or []
        print(json.dumps(item,ensure_ascii=False,indent=2)[:2800])
    else:
        print(summary["endpoint"].upper()+" FIRST RECORD (private schema preview):")
        print(json.dumps(summary.get("first_row") or summary.get("schema_preview"),ensure_ascii=False,indent=2)[:3500])

def run(root,key,watch,interval):
    client=Client(key)
    archive=Archive(root)
    summaries={}
    try:
        # Competition discovery is deliberately independent of the SportyBet filters.
        summaries["competitions"]=query(client,archive,"competitions",{})
        display_first(summaries["competitions"])
        archive.report(summaries)
        cycle=0
        while True:
            cycle+=1
            for name in ("fixtures","results"):
                # Data from competing game types is not joined to the old VFL engine.
                summaries[name]=query(client,archive,name,{"provider":"sportybet","limit":200,"page":1})
                archive.report(summaries)
                if cycle==1:display_first(summaries[name])
            print(f"Saved: {archive.db}",flush=True)
            print(f"Report: {archive.report(summaries)}",flush=True)
            print("Raw capture only: source identity and exact Over/Under 1.5 fields require review.",flush=True)
            if not watch:
                return 0
            if all(summaries[name]["count"] in (0,None) for name in ("fixtures","results")):
                print("No recognized fixture or result rows; stopping rather than repeatedly polling an empty/unknown feed.")
                return 0
            delay=next_interval(interval,client.remaining)
            if delay is None:
                print("Continuous polling paused: unknown or insufficient quota. Review API dashboard before restarting.")
                return 0
            if client.rate_remaining==0:
                print("Per-minute limit reached. Polling stopped.")
                return 0
            print(f"Next automatic collection in {delay}s, adjusted for reported daily quota. Ctrl+C stops.",flush=True)
            time.sleep(delay)
    except FeedStop as e:
        print("COLLECTOR STOPPED:",e,flush=True)
        if summaries:
            print("Retained partial report:",archive.report(summaries))
        return 1
    except KeyboardInterrupt:
        print("\nCollector stopped by operator. Saved records retained.")
        return 0
    finally:
        archive.close()

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--watch",action="store_true",help="Repeat with quota-aware pacing")
    ap.add_argument("--interval",type=int,default=180,help="Minimum seconds between cycles (>=60)")
    ap.add_argument("--root",type=Path,default=Path(__file__).resolve().parent)
    a=ap.parse_args()
    if a.interval<60:ap.error("--interval must be at least 60 seconds")
    key=os.environ.get("REALNAPS_API_KEY") or getpass.getpass("Realnaps API key (hidden): ")
    key=key.strip()
    if not key or "\n" in key or "\r" in key:
        print("No valid key was entered.")
        return 1
    return run(a.root.resolve(),key,a.watch,a.interval)

if __name__=="__main__":
    sys.exit(main())
