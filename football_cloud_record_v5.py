"""Automatic, immutable Over 1.5 research observations for the cloud engine.

Requires deployed football_cloud_dino_v4.py and football_cloud_jobs_v3.py.
Records V3 and V4 independently; consumes no upstream odds credits.
Does not change models, grading, selection thresholds, or booking.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB = DATA / "real_football.db"
PREFIX = "CLOUD_RECORD_V5:"
RECORD_JOBS = ("record-v3", "record-v4")
PROBABILITIES = ("legacy", "raw", "cal", "consensus", "market")


def ts(value):
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("Missing timezone")
    return value


def obs_key(model, r):
    import over15_consensus_v3 as g
    return g.event_key(model, r)


def source_rows(db):
    # Read-only direct evidence; never contact or scrape the provider.
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as c:
        return {str(e): (k, status, updated, raw) for e, k, status, updated, raw in c.execute(
            "SELECT event_id,kickoff_utc,status,updated_at,raw_json FROM fixtures")}


def eligible(r, sources, stamp, age):
    """Keep the production V3 gates and check that data remains fresh at insert."""
    try:
        eid = str(r["id"])
        match = sources.get(eid)
        if not eid.startswith("dino:") or not match:
            return None, "Not a verified Dino fixture"
        k, status, updated, raw = match
        event = json.loads(raw)
        if event.get("_source") != "dino.markets" or event.get("_book") != "sportybet_ng" or event.get("_booking_eligible") is not False:
            return None, "Source mismatch"
        if event.get("eventId") != eid or "dino:" + str(event.get("_source_event_id")) != eid:
            return None, "Provider identity mismatch"
        kickoff, captured, observed = ts(r["kickoff"]), ts(r["captured"]), ts(updated)
        if status != "not start" or ts(k) != kickoff or not observed <= captured <= stamp < kickoff:
            return None, "Fixture no longer pre-kickoff"
        if not stamp - timedelta(minutes=age) <= observed <= stamp:
            return None, "Stale fixture at recording"
        if ts(event["_as_of"]) != observed:
            return None, "Source timestamp mismatch"
        if any(type(r.get(p)) not in (float, int) or not math.isfinite(r[p]) or not 0 <= r[p] <= 1 for p in PROBABILITIES):
            return None, "Invalid probability"
        if any(type(r.get(p)) not in (float, int) or not math.isfinite(r[p]) or r[p] <= 1 for p in ("over", "under")):
            return None, "Invalid odds"
        # Raw prices and the stored snapshot were already compared by g.upcoming.
        return dict(r, fixture_source="dino.markets", bookmaker="sportybet_ng",
                    fixture_snapshot_at=observed.isoformat(),
                    recording_process="cloud-record-v5", paper_only=True), None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None, "Invalid recording evidence"


def append_first(c, model, rows, sources, age, clock, weights=None):
    """Preserve first observations, hold same canonical match under changed IDs."""
    import over15_consensus_v3 as g
    import over15_accuracy_v4 as a
    holds = Counter()
    recorded = 0
    # Journals retain existing values and IDs. Invalid old rows make this fail closed.
    with c:
        c.execute("BEGIN IMMEDIATE")
        existing = {str(i): json.loads(body) for i, body in c.execute("SELECT id,body FROM paper")}
        keys = {obs_key(model, r) for r in existing.values()}
        incoming = Counter(obs_key(model, r) for r in rows)
        for r in rows:
            eid = str(r["id"])
            k = obs_key(model, r)
            if eid in existing:
                holds["Already recorded"] += 1
                continue
            if k in keys or incoming[k] != 1 or k[2] == k[3]:
                holds["Duplicate or ambiguous fixture identity"] += 1
                continue
            out, reason = eligible(r, sources, clock(), age)
            if reason:
                holds[reason] += 1
                continue
            if weights is not None:
                p = a.predict(out, weights)
                if type(p) not in (int,float) or not math.isfinite(p) or not 0 <= p <= 1:
                    holds["Invalid V4 estimate"] += 1
                    continue
                out.update(v4=p, v4_version="low-score-v4-shadow-1")
            # Recheck immediately before the durable local insertion.
            checked, reason = eligible(out, sources, clock(), age)
            if reason:
                holds[reason] += 1
                continue
            n = c.execute("INSERT OR IGNORE INTO paper VALUES (?,?)",
                          (eid, g.safe_json(checked))).rowcount
            recorded += n
            if n:
                keys.add(k)
                existing[eid] = checked
    return recorded, holds


def collect_forecasts(g, db, stamp, state):
    rows, held = [], Counter()
    for day in ("today", "tomorrow"):
        data, reasons = g.upcoming(db, stamp, day, state)
        rows.extend(data)
        held.update(reasons)
    return rows, held


def record(job):
    import over15_consensus_v3 as g
    import over15_accuracy_monitor_v4 as monitor
    if job not in RECORD_JOBS:
        raise ValueError("Unknown job")
    age = int(os.getenv("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES", "30"))
    if not 1 <= age <= 1440:
        raise ValueError("Invalid freshness gate")
    stamp = g.now()
    sources = source_rows(DB)
    # Avoid training on each empty/stale scan.
    fresh = []
    for eid, (k,status,u,raw) in sources.items():
        if not eid.startswith("dino:") or status != "not start":
            continue
        try:
            if stamp < ts(k) and stamp-timedelta(minutes=age) <= ts(u) <= stamp:
                fresh.append(eid)
        except (ValueError,AttributeError,TypeError):
            continue
    connection = g.journal(ROOT, True) if job == "record-v3" else monitor.connect(True)
    with closing(connection) as c:
        if not fresh:
            return {"status":"ok","recorded":0,"eligible":0,"held":{"No fresh Dino snapshots":1}}
        state = g.state(DB, stamp)
        model, history = state[0][:2]
        stamp = g.now()
        rows, holds = collect_forecasts(g, DB, stamp, state)
        rows = [r for r in rows if str(r["id"]) in fresh]
        weights = None
        if job == "record-v4" and rows:
            # Existing frozen V4 weights are preserved. Create once only if absent.
            weights = monitor.frozen_model(c, model, history)
            if weights is None:
                raise RuntimeError("No frozen V4 weights")
            stamp = g.now()
            state = g.state(DB, stamp)
            model, history = state[0][:2]
            rows, holds = collect_forecasts(g, DB, stamp, state)
            rows = [r for r in rows if str(r["id"]) in fresh]
        n, rejected = append_first(c, model, rows, sources, age, g.now, weights)
        holds.update(rejected)
    return {"status":"ok","recorded":n,"eligible":len(rows),
            "held":dict(holds),"source":"Dino / SportyBet NG","paper_only":True}


def child(job):
    if os.getenv("RENDER","").lower()!="true" or not (DATA/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only record job")
    try:
        report = record(job)
    except Exception as exc:
        import football_cloud_cycle_v2 as repair
        report = {"status":"failed","reason":repair.classify(exc)}
    print(PREFIX + json.dumps(report,sort_keys=True),flush=True)


def run_record(job):
    try:
        r = subprocess.run([sys.executable,str(Path(__file__).resolve()),"--record-child",job],
            cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            timeout=95,encoding="utf-8",errors="replace")
        reports=[x[len(PREFIX):] for x in r.stdout.splitlines() if x.startswith(PREFIX)]
        if r.returncode or len(reports)!=1:
            raise RuntimeError("Record subprocess failed")
        obj=json.loads(reports[0])
        if not isinstance(obj,dict):
            raise ValueError("Invalid record report")
        return obj
    except Exception as exc:
        import football_cloud_cycle_v2 as repair
        return {"status":"failed","reason":repair.classify(exc)}


def serve():
    import football_cloud_jobs_v3 as jobs
    import football_cloud_dino_v4 as dino
    jobs.SCOPE.update({"record-v3":(jobs.MAIN,jobs.V3),
                       "record-v4":(jobs.MAIN,jobs.V4)})
    jobs.WRITES.update({"record-v3":jobs.V3,"record-v4":jobs.V4})
    original=jobs.run_child
    jobs.run_child=lambda job:run_record(job) if job in RECORD_JOBS else original(job)
    print("V5: automatic V3/V4 paper recording enabled; existing fixture and grading jobs unchanged.",flush=True)
    dino.serve()


def workflow_v4(base):
    return (base.replace("run_job grade-v3 || failed=1","run_job fixtures || failed=1\n            run_job grade-v3 || failed=1")
            .replace('          echo "Fixture collection paused: provider did not return usable JSON."\n',"")
            .replace("timeout-minutes: 14","timeout-minutes: 18"))


def workflow_v5(old):
    marker="            run_job fixtures || failed=1"
    if old.count(marker)!=1 or old.count("timeout-minutes: 18")!=1:
        raise ValueError("Unexpected v4 workflow")
    # Recording only follows a confirmed fixture job. Grading is independent.
    return old.replace(marker, """            if run_job fixtures; then
              run_job record-v3 || failed=1
              run_job record-v4 || failed=1
            else
              failed=1
              echo 'New recording skipped: fixture collection not confirmed.'
            fi""").replace("timeout-minutes: 18","timeout-minutes: 25")


def install_workflow():
    import football_cloud_jobs_v3 as jobs
    p=ROOT/".github"/"workflows"/"football-auto-refresh.yml"
    old=workflow_v4(jobs.WORKFLOW)
    new=workflow_v5(old)
    current=p.read_text(encoding="utf-8")
    if current==new:
        print("Workflow already installed.");return
    if current!=old:
        raise RuntimeError("Existing workflow differs; no files changed. Send existing YAML.")
    backup=p.with_name(p.name+".record-v5-backup")
    if backup.exists() and backup.read_text(encoding="utf-8")!=old:
        raise RuntimeError("Backup conflict")
    backup.write_text(old,encoding="utf-8")
    p.write_text(new,encoding="utf-8")
    print("Workflow updated: "+str(p.relative_to(ROOT)))


def selftest():
    import over15_consensus_v3 as g
    from src import model
    stamp = g.now().replace(microsecond=0)
    observed=stamp-timedelta(minutes=2)
    kickoff=stamp+timedelta(hours=5)
    eid="dino:"+"a"*32
    r={"id":eid,"competition":"Premier League","home":"Aston Villa","away":"Leeds United",
       "captured":stamp.isoformat(),"kickoff":kickoff.isoformat(),
       "legacy":.81,"raw":.82,"cal":.80,"consensus":.805,"market":.79,"over":1.25,"under":4.1}
    raw={"_source":"dino.markets","_book":"sportybet_ng","_booking_eligible":False,
         "eventId":eid,"_source_event_id":"a"*32,"_as_of":observed.isoformat()}
    sources={eid:(kickoff.isoformat(),"not start",observed.isoformat(),json.dumps(raw))}
    assert eligible(r,sources,stamp,30)[1] is None
    assert eligible(r,sources,stamp+timedelta(minutes=31),30)[1]=="Stale fixture at recording"
    assert eligible(r,sources,kickoff,30)[1]=="Fixture no longer pre-kickoff"
    assert eligible(dict(r,market=float("nan")),sources,stamp,30)[1]=="Invalid probability"
    assert eligible(dict(r,id="native"),sources,stamp,30)[1]=="Not a verified Dino fixture"
    with tempfile.TemporaryDirectory() as td, closing(sqlite3.connect(Path(td)/"paper.db")) as c:
        c.execute("CREATE TABLE paper(id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        c.commit()
        assert append_first(c,model,[r],sources,30,lambda:stamp)[0]==1
        assert append_first(c,model,[dict(r,legacy=.99)],sources,30,lambda:stamp)[0]==0
        assert json.loads(c.execute("SELECT body FROM paper").fetchone()[0])["legacy"]==.81
        # Existing same fixture under another provider ID is held.
        alternate=dict(r,id="dino:"+"b"*32)
        assert append_first(c,model,[alternate],sources,30,lambda:stamp)[1]["Duplicate or ambiguous fixture identity"]==1
        assert c.execute("SELECT COUNT(*) FROM paper").fetchone()==(1,)
        # Exercise the actual V4 prediction implementation with fixed test weights.
        c.execute("DELETE FROM paper")
        c.commit()
        full=dict(r,league=.79,lh=1.6,la=1.1,low=[.05,.08,.07],
                  h_under=.2,a_under=.3,h_zero=.1,a_zero=.2,h_cs=.2,a_cs=.1)
        weights=([0.0]*13,[1.0]*13,[0.0]*14)
        assert append_first(c,model,[full],sources,30,lambda:stamp,weights)[0]==1
        saved=json.loads(c.execute("SELECT body FROM paper").fetchone()[0])
        assert abs(saved["v4"]-.81)<1e-9
        assert saved["v4_version"]=="low-score-v4-shadow-1"
        c.close()
    # Verify deterministic installer changes without requiring the cloud gateway.
    v4="    timeout-minutes: 18\n            run_job fixtures || failed=1\n            run_job grade-v3 || failed=1\n"
    v5=workflow_v5(v4)
    assert v5.index("run_job fixtures")<v5.index("run_job record-v3")<v5.index("run_job record-v4")<v5.index("run_job grade-v3")
    assert "timeout-minutes: 25" in v5
    print("PASS: pre-kickoff/freshness gates, source identity, immutable first forecast, cross-ID duplicate held, V4 frozen-weight calculation, independent workflow order.")
    print("Live Neon and Render not tested here.")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--serve",action="store_true")
    g.add_argument("--install-workflow",action="store_true")
    g.add_argument("--self-test",action="store_true")
    g.add_argument("--record-child",choices=RECORD_JOBS)
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.install_workflow:install_workflow()
    elif a.serve:serve()
    else:child(a.record_child)
