"""Cloud refresh reliability upgrade. Requires existing football_cloud_free.py.

Render start command: python football_cloud_cycle_v2.py --serve
Keeps the original gateway, Neon schema, models, and authenticated /cloud-cycle.
Separates fixture, result, and immutable paper-grading stages. No betting.
"""
from __future__ import annotations
import argparse
from collections import Counter
from contextlib import closing
import gc
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
MAIN = DATA / "real_football.db"
RESEARCH = DATA / "league_research"
RESULTS = RESEARCH / "match_results_cache.db"
V3 = RESEARCH / "over15_consensus_v3.db"
V4 = RESEARCH / "over15_v4_shadow.db"
PREFIX = "CLOUD_STAGE_V2:"
CHUNK = 32 * 1024
LAST = None


def digest(b):
    return hashlib.sha256(b).hexdigest()


def classify(exc):
    """Fixed, non-secret diagnostic categories. Do not log response bodies or URLs."""
    msg = str(exc).lower()
    match = re.search(r'\b(401|403|404|429|500|502|503|504)\b', msg)
    if match:
        return "HTTP " + match.group(1)
    if "timeout" in msg or "timed out" in msg:
        return "Network timeout"
    if "ssl" in msg or "certificate" in msg:
        return "TLS failure"
    if "json" in msg or "expecting value" in msg:
        return "Invalid JSON response"
    if "name resolution" in msg or "failed to resolve" in msg:
        return "DNS failure"
    if "empty" in msg or "no usable" in msg:
        return "Empty or unusable feed"
    return type(exc).__name__


def output(result):
    print(PREFIX + json.dumps(result, sort_keys=True), flush=True)


def fixture_stage():
    from src import collector, sportybet
    codes = Counter()
    original = sportybet.SportyBetClient.__init__
    def setup(self):
        original(self)
        def hook(response, *args, **kwargs):
            codes[int(response.status_code)] += 1
            # Access denials are not bypassed or retried.
            if response.status_code in (401, 403):
                raise sportybet.SportyBetError("Provider HTTP " + str(response.status_code))
            return response
        self.session.hooks["response"].append(hook)
    sportybet.SportyBetClient.__init__ = setup
    try:
        record = collector.collect(None)
        saved = int(record.get("saved", 0))
        odds = int(record.get("odds_upserts", 0))
        if saved <= 0 or odds <= 0:
            return {"status":"failed", "reason":"No usable upcoming fixtures or odds", "http":dict(codes)}
        return {"status":"ok","fixtures":saved,"odds":odds,"http":dict(codes)}
    except Exception as exc:
        return {"status":"failed","reason":classify(exc),"http":dict(codes)}
    finally:
        sportybet.SportyBetClient.__init__ = original


def results_stage():
    import paper_dashboard_v4_repaired as d
    try:
        status = d.results_refresh(ROOT)
        if status.startswith("Source score archive refreshed:"):
            match = re.search(r'(\d+) completed score records', status)
            return {"status":"ok","source_rows":int(match.group(1)) if match else None}
        if status.startswith("Refresh cooldown"):
            # A cooldown following a failed attempt is not a successful refresh.
            with closing(d.results_open(ROOT)) as c:
                season = d.results_season(d.daily_two_day(d.utc()))[0]
                last = c.execute("SELECT error,sha FROM captures WHERE season=? ORDER BY id DESC LIMIT 1",(season,)).fetchone()
                if last and not last[0] and last[1] and c.execute("SELECT 1 FROM archives WHERE sha=?",(last[1],)).fetchone():
                    return {"status":"cooldown","reason":"Last successful archive retained"}
            return {"status":"failed","reason":"No confirmed successful archive for current cooldown"}
        if status.startswith("Refresh failed"):
            return {"status":"failed","reason":classify(RuntimeError(status))}
        return {"status":"failed","reason":"Result refresh not confirmed"}
    except Exception as exc:
        return {"status":"failed","reason":classify(exc)}


def grades_stage(fresh):
    import over15_consensus_v3 as g
    import over15_accuracy_monitor_v4 as m
    out = {}
    try:
        stamp = g.now()
        new, graded = g.track(ROOT, MAIN, stamp, g.state(MAIN,stamp), collect=fresh)
        out["v3"] = {"status":"ok","recorded":int(new),"graded":int(graded)}
    except Exception as exc:
        out["v3"] = {"status":"failed","reason":classify(exc)}
    original = g.upcoming
    try:
        if not fresh:
            # Grade existing records only. Do not make fresh claims from old odds.
            g.upcoming = lambda *a, **k: ([],Counter({"Fresh provider collection unavailable":1}))
        m.cycle()
        match = re.search(r'New first observations (\d+); new grades (\d+)',m.STATUS)
        out["v4"] = {"status":"ok","recorded":int(match.group(1)) if match else None,
                     "graded":int(match.group(2)) if match else None}
    except Exception as exc:
        out["v4"] = {"status":"failed","reason":classify(exc)}
    finally:
        g.upcoming = original
    return out


def child(stage, fresh=False):
    # Only run against the cloud cache, never the Windows master database.
    if os.getenv("RENDER","").lower() != "true" or not (DATA/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only stage")
    if stage == "fixtures":
        result = fixture_stage()
    elif stage == "results":
        result = results_stage()
    else:
        result = grades_stage(fresh)
    output(result)


def run_stage(stage, timeout, fresh=False):
    try:
        args = [sys.executable,str(Path(__file__).resolve()),"--internal-stage",stage]
        if fresh:
            args.append("--fresh")
        r = subprocess.run(args,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL,timeout=timeout,encoding="utf-8",errors="replace")
        records = [ln[len(PREFIX):] for ln in r.stdout.splitlines() if ln.startswith(PREFIX)]
        if r.returncode != 0 or len(records)!=1:
            return {"status":"failed","reason":"Stage subprocess failed"}
        obj = json.loads(records[0])
        if not isinstance(obj,dict):
            raise ValueError("Invalid stage output")
        return obj
    except subprocess.TimeoutExpired:
        return {"status":"failed","reason":"Stage timeout"}
    except Exception as exc:
        return {"status":"failed","reason":classify(exc)}


def snapshot_db(source, directory):
    if not source.exists():
        return None
    dest = directory/source.name
    with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as c, closing(sqlite3.connect(dest)) as out:
        c.backup(out)
        if out.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise ValueError("Checkpoint safety backup failed")
    return dest


def restore_db(dest, backup):
    # All stage subprocesses have already exited; no other engine job runs.
    gc.collect()
    for suffix in ("-wal","-shm","-journal"):
        Path(str(dest)+suffix).unlink(missing_ok=True)
    if backup is None:
        dest.unlink(missing_ok=True)
    else:
        dest.parent.mkdir(parents=True,exist_ok=True)
        backup.replace(dest)


def cycle():
    """Run independent bounded stages; successful source work is retained on partial failure."""
    global LAST
    LAST = None
    with tempfile.TemporaryDirectory(dir=DATA,prefix=".cycle-safety-") as folder:
        td=Path(folder)
        backups={p:snapshot_db(p,td) for p in (MAIN,RESULTS,V3,V4)}
        fixtures=run_stage("fixtures",90)
        fresh=fixtures.get("status")=="ok"
        if not fresh:
            restore_db(MAIN,backups[MAIN])
        print("Fixture stage:",json.dumps(fixtures,sort_keys=True),flush=True)
        results=run_stage("results",75)
        if results.get("status") not in ("ok","cooldown"):
            restore_db(RESULTS,backups[RESULTS])
        print("Results stage:",json.dumps(results,sort_keys=True),flush=True)
        grades=run_stage("grades",105,fresh)
        reports={}
        for name,path in (("v3",V3),("v4",V4)):
            report=grades.get(name,grades)
            if report.get("status")!="ok":
                restore_db(path,backups[path])
            reports[name]=report
            print(name.upper()+" grading:",json.dumps(report,sort_keys=True),flush=True)
        LAST={"fixtures":fixtures,"results":results,**reports}
        if not any(r.get("status") in ("ok","cooldown") for r in LAST.values()):
            raise RuntimeError("All cloud refresh stages failed; previous data retained")


def chunk_put(db,p,row):
    """Preserve original durable table, transfer 32 KiB at a time within the outer transaction."""
    import football_cloud_free as free
    n,h,payload=row
    db.run("CREATE TEMP TABLE IF NOT EXISTS football_cycle_transfer_v2 (part INTEGER PRIMARY KEY,payload BYTEA NOT NULL) ON COMMIT DROP")
    db.run("TRUNCATE football_cycle_transfer_v2")
    for i,start in enumerate(range(0,len(payload),CHUNK)):
        db.run("INSERT INTO football_cycle_transfer_v2(part,payload) VALUES (:i,:b)",i=i,b=payload[start:start+CHUNK])
    if not payload:
        db.run("INSERT INTO football_cycle_transfer_v2(part,payload) VALUES (0,decode('','hex'))")
    db.run("INSERT INTO "+free.TABLE+" (path,raw_size,sha256,payload) "
           "SELECT :p,:n,:h,string_agg(payload,decode('','hex') ORDER BY part) FROM football_cycle_transfer_v2 "
           "ON CONFLICT(path) DO UPDATE SET raw_size=EXCLUDED.raw_size,sha256=EXCLUDED.sha256,payload=EXCLUDED.payload,updated_at=now()",
           p=p,n=n,h=h)
    actual=db.run("SELECT octet_length(payload),encode(sha256(payload),'hex') FROM "+free.TABLE+" WHERE path=:p",p=p)
    if actual!=[[len(payload),digest(payload)]]:
        raise RuntimeError("Cloud transfer checksum mismatch")


def final_response(status,body):
    if status!=200 or LAST is None:
        return status,body
    marker=b"Cloud cycle committed to Neon." if isinstance(body,bytes) else "Cloud cycle committed to Neon."
    if not body.startswith(marker):
        return status,body
    complete=all(x.get("status") in ("ok","cooldown") for x in LAST.values())
    if complete:
        return status,body
    # The base gateway calls send only AFTER the PostgreSQL transaction commits.
    return 207,"Partial cloud cycle committed to Neon: "+json.dumps(LAST,sort_keys=True)


def serve():
    import football_cloud_free as free
    import football_cloud as gateway
    original_gateway=gateway.gateway_handler
    def patched_gateway(key):
        base=original_gateway(key)
        class Parent(base):
            def send(self,status,body,headers=()):
                if self.path=="/cloud-cycle":
                    status,body=final_response(status,body)
                try:
                    return super().send(status,body,headers)
                except (BrokenPipeError,ConnectionResetError):
                    # A disconnected HTTP client does not undo a completed commit.
                    return None
        return Parent
    gateway.gateway_handler=patched_gateway
    free.cycle=cycle
    free.put=chunk_put
    print("Cloud cycle v2: independent fixture, result and grading stages; chunked writes.",flush=True)
    free.serve()


def selftest():
    global LAST
    assert classify(RuntimeError("HTTP 403 denied"))=="HTTP 403"
    assert classify(OSError("write operation timed out"))=="Network timeout"
    secret="private-value"
    assert secret not in classify(ValueError(secret))
    msg="Cloud cycle committed to Neon. Updated files: 2"
    LAST={"fixtures":{"status":"failed","reason":"HTTP 403"},"results":{"status":"ok"},"v3":{"status":"ok"},"v4":{"status":"ok"}}
    assert final_response(200,msg)[0]==207
    assert final_response(503,"failure")[0]==503
    assert final_response(200,"Gateway process running")[0]==200
    LAST["fixtures"]={"status":"ok"}
    assert final_response(200,msg)==(200,msg)
    LAST=None
    with tempfile.TemporaryDirectory() as td:
        folder=Path(td)
        p=folder/"db.sqlite"
        with closing(sqlite3.connect(p)) as c,c:
            c.execute("CREATE TABLE t (n INTEGER)")
            c.execute("INSERT INTO t VALUES (1)")
        backupdir=folder/"safe";backupdir.mkdir()
        saved=snapshot_db(p,backupdir)
        with closing(sqlite3.connect(p)) as c,c:
            c.execute("UPDATE t SET n=2")
        restore_db(p,saved)
        with closing(sqlite3.connect(p)) as c:
            assert c.execute("SELECT n FROM t").fetchone()==(1,)
    print("PASS: safe failure classification, partial vs full completion, SQLite rollback backup.")
    print("Live SportyBet, Render and Neon cycle not tested here.")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--serve",action="store_true")
    group.add_argument("--self-test",action="store_true")
    group.add_argument("--internal-stage",choices=("fixtures","results","grades"))
    parser.add_argument("--fresh",action="store_true")
    args=parser.parse_args()
    if args.self_test:selftest()
    elif args.serve:serve()
    else:child(args.internal_stage,args.fresh)
