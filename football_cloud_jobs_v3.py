"""Cloud results and grading jobs, separated and independently committed.

Requires football_cloud.py, football_cloud_free.py and football_cloud_cycle_v2.py.
Render start: python football_cloud_jobs_v3.py --serve
Install the GitHub Actions workflow locally: --install-workflow
SportyBet fixture retrieval is intentionally paused until a supported feed is available.
"""
from __future__ import annotations
import argparse
from collections import Counter
from contextlib import closing
import gc
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
MAIN = "real_football.db"
RESULTS = "league_research/match_results_cache.db"
V2 = "league_research/over15_challenger_paper.db"
V3 = "league_research/over15_consensus_v3.db"
V4 = "league_research/over15_v4_shadow.db"
SCOPE = {"results": (RESULTS,), "grade-v3": (MAIN,RESULTS,V2,V3),
         "grade-v4": (MAIN,RESULTS,V4)}
WRITES = {"results":RESULTS,"grade-v3":V3,"grade-v4":V4}
PREFIX = "CLOUD_JOB_V3:"
WORKFLOW = r"""name: Football Research - automatic refresh

on:
  workflow_dispatch:
    inputs:
      job:
        description: 'Run results only, or results plus grading'
        type: choice
        default: results-only
        options:
          - results-only
          - all
  schedule:
    - cron: '17 */6 * * *'

permissions: {}
concurrency:
  group: football-cloud-refresh
  cancel-in-progress: false

jobs:
  refresh:
    if: github.event_name == 'workflow_dispatch' || vars.AUTO_REFRESH_ENABLED == 'true'
    runs-on: ubuntu-latest
    timeout-minutes: 14
    env:
      ENGINE_GATEWAY_KEY: ${{ secrets.ENGINE_GATEWAY_KEY }}
      ENGINE_URL: https://football-research-engine.onrender.com
      RUN_MODE: ${{ github.event_name == 'schedule' && 'all' || inputs.job }}
    steps:
      - name: Independent results and grading jobs
        shell: bash
        run: |
          set -euo pipefail
          if [[ -z "${ENGINE_GATEWAY_KEY:-}" ]]; then
            echo "Missing ENGINE_GATEWAY_KEY secret."
            exit 1
          fi
          body="$(mktemp)"
          trap 'rm -f "$body"' EXIT
          ready=false
          for attempt in 1 2 3 4; do
            if http="$(curl -sS --connect-timeout 20 --max-time 60 -o "$body" -w '%{http_code}' "$ENGINE_URL/__cloud_health")"; then
              if [[ "$http" == 200 ]] && grep -Fxq 'Gateway process running' "$body"; then
                ready=true
                break
              fi
            fi
            sleep 10
          done
          [[ "$ready" == true ]] || { echo 'Backend unavailable'; exit 1; }
          failed=0
          run_job() {
            local job="$1" code
            if ! code="$(curl -sS --connect-timeout 20 --max-time 150 --request POST --header 'Content-Length: 0' --header "X-Engine-Gateway-Key: $ENGINE_GATEWAY_KEY" -o "$body" -w '%{http_code}' "$ENGINE_URL/cloud-$job")"; then
              echo "$job: completion not confirmed"
              return 1
            fi
            if [[ "$code" != 200 ]] || ! grep -Fq "Cloud job committed to Neon: $job | " "$body"; then
              echo "$job: not confirmed (HTTP $code)"
              return 1
            fi
            cat "$body"
            printf '\n'
          }
          run_job results || failed=1
          if [[ "$RUN_MODE" == all ]]; then
            run_job grade-v3 || failed=1
            run_job grade-v4 || failed=1
          fi
          echo "Fixture collection paused: provider did not return usable JSON."
          exit "$failed"
"""


def install_workflow():
    p=ROOT/".github"/"workflows"/"football-auto-refresh.yml"
    p.parent.mkdir(parents=True,exist_ok=True)
    if p.exists():
        old=p.read_text(encoding="utf-8")
        if old==WORKFLOW:
            print("Workflow already installed.")
            return
        if "football-cloud-refresh" not in old or "/cloud-cycle" not in old:
            raise RuntimeError("Existing workflow differs from known version; refusing overwrite.")
        backup=p.with_name(p.name+".bak")
        if backup.exists() and backup.read_text(encoding="utf-8")!=old:
            raise RuntimeError("Existing workflow backup differs; refusing overwrite.")
        backup.write_text(old,encoding="utf-8")
    p.write_text(WORKFLOW,encoding="utf-8")
    print("Updated:",p.relative_to(ROOT))


def child(job):
    if os.getenv("RENDER","").lower()!="true" or not (DATA/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only job")
    import football_cloud_cycle_v2 as repair
    try:
        if job=="results":
            report=repair.results_stage()
        else:
            import over15_consensus_v3 as g
            stamp=g.now()
            # Grade immutable existing probabilities without retraining or creating picks.
            model,rows,_=g.v.load(DATA/MAIN,stamp)
            if not (DATA/RESULTS).is_file():
                raise ValueError("No results archive")
            if job=="grade-v3":
                # With collect=False the existing grader consumes only model and history rows.
                _,count=g.track(ROOT,DATA/MAIN,stamp,((model,rows),None),collect=False)
                report={"status":"ok","new_grades":count}
            else:
                import over15_accuracy_monitor_v4 as m
                if not (DATA/V4).is_file():
                    report={"status":"ok","new_grades":0,"reason":"No existing V4 records"}
                else:
                    obs,existing=m.snapshot()
                    archive,_=g.archive_index(ROOT,stamp,model)
                    known=m.known_rows(rows)
                    fixtures=m.current_fixtures(DATA/MAIN)
                    keys=Counter(g.event_key(model,r) for r in obs)
                    count=0
                    # Same source evidence and immutable insertion rule as the original V4 cycle.
                    with closing(m.connect(True)) as c,c:
                        for r in obs:
                            eid=str(r["id"])
                            if eid in existing or m.changed(model,r,fixtures) or keys[g.event_key(model,r)]!=1:
                                continue
                            grade,_=g.candidate(r,model,archive,known,stamp)
                            if grade is not None:
                                count+=c.execute("INSERT OR IGNORE INTO grades VALUES (?,?,?,?,?,?,?)",
                                                 (eid,*grade,stamp.isoformat())).rowcount
                    report={"status":"ok","new_grades":count}
    except Exception as exc:
        report={"status":"failed","reason":repair.classify(exc)}
    print(PREFIX+json.dumps(report,sort_keys=True),flush=True)


def run_child(job):
    import football_cloud_cycle_v2 as repair
    try:
        r=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--job-child",job],
                         cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL,timeout=85,encoding="utf-8",errors="replace")
        results=[line[len(PREFIX):] for line in r.stdout.splitlines() if line.startswith(PREFIX)]
        if r.returncode or len(results)!=1:
            return {"status":"failed","reason":"Job subprocess failed"}
        obj=json.loads(results[0])
        if not isinstance(obj,dict):
            raise ValueError("Invalid job response")
        return obj
    except subprocess.TimeoutExpired:
        return {"status":"failed","reason":"Job timeout"}
    except Exception as exc:
        return {"status":"failed","reason":repair.classify(exc)}


def sidecars(path):
    return (Path(str(path)+s) for s in ("-wal","-shm","-journal"))


def hydrate_scope(db,remote,job):
    import football_cloud_free as f
    if MAIN not in remote:
        raise ValueError("Master seed missing")
    gc.collect()
    for rel in SCOPE[job]:
        p=DATA/rel
        for side in sidecars(p):
            side.unlink(missing_ok=True)
        if rel not in remote:
            p.unlink(missing_ok=True)
            if rel in (MAIN,RESULTS) and job!="results":
                raise ValueError("Required database not published")
            continue
        n,h,_=remote[rel]
        if p.is_file() and p.stat().st_size==n and f.fc.digest(p)==h:
            continue
        size,sha,payload=db.run("SELECT raw_size,sha256,payload FROM "+f.TABLE+" WHERE path=:p",p=rel)[0]
        raw=f.unpack(size,sha,payload)
        p.parent.mkdir(parents=True,exist_ok=True)
        tmp=p.with_name("."+p.name+".job-hydrate")
        tmp.write_bytes(raw)
        tmp.replace(p)


def persist_scope(db,remote,job):
    import football_cloud_free as f
    import football_cloud_cycle_v2 as repair
    rel=WRITES[job];p=DATA/rel
    if not p.is_file():
        # Grade-only V4 can legitimately have no previous journal or new rows.
        if job=="grade-v4" and rel not in remote:
            return 0
        raise ValueError("Job output database missing")
    gc.collect()
    with closing(sqlite3.connect(p,timeout=5)) as c:
        if c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]!=0:
            raise RuntimeError("SQLite checkpoint busy")
        if c.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise ValueError("Job database integrity failure")
    if Path(str(p)+"-journal").exists():
        raise ValueError("SQLite rollback journal still active")
    n=p.stat().st_size
    if n>f.MAX_FILE:
        raise ValueError("Job database cap")
    h=f.fc.digest(p)
    if rel in remote and remote[rel][:2]==(n,h):
        return 0
    row=f.pack(p.read_bytes())
    if row[:2]!=(n,h):
        raise ValueError("Source changed during save")
    combined=dict(remote);combined[rel]=(n,h,len(row[2]))
    f.check_limits(combined)
    repair.chunk_put(db,rel,row)
    return 1


def execute_job(job):
    import football_cloud_free as f
    with f.transaction() as db:
        remote=f.inventory(db)
        hydrate_scope(db,remote,job)
        report=run_child(job)
        print("Cloud job "+job+": "+json.dumps(report,sort_keys=True),flush=True)
        if report.get("status") not in ("ok","cooldown"):
            raise RuntimeError("Job failed; previous committed data retained")
        changed=persist_scope(db,remote,job)
    # Success is emitted only after the PostgreSQL transaction completes.
    result="Cloud job committed to Neon: "+job+" | "+json.dumps({**report,"updated_files":changed},sort_keys=True)
    print(result,flush=True)
    return result


def serve():
    import football_cloud_free as f
    import football_cloud_cycle_v2 as repair
    original_server=f.HTTPServer
    lock=threading.Lock()
    key=os.getenv("ENGINE_GATEWAY_KEY","")
    f.put=repair.chunk_put
    jobs={"/cloud-"+job:job for job in SCOPE}
    def server_factory(address,handler,*args,**kwargs):
        if address[0]!="0.0.0.0":
            return original_server(address,handler,*args,**kwargs)
        class Public(handler):
            def send(self,status,body,headers=()):
                try:
                    return super().send(status,body,headers)
                except (BrokenPipeError,ConnectionResetError):
                    return None
            def forward(self,method):
                special=self.path in jobs or self.path=="/cloud-cycle"
                if special:
                    values=self.headers.get_all("X-Engine-Gateway-Key",[])
                    if len(values)!=1 or not f.fc.equal(values[0],key):
                        return self.send(403,"Forbidden")
                    if method!="POST":
                        return self.send(405,"POST required")
                    if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length","0")!="0":
                        return self.send(400,"No request body allowed")
                    if self.path=="/cloud-cycle":
                        return self.send(409,"Combined cycle paused; use individual result and grading jobs.")
                if not lock.acquire(blocking=False):
                    return self.send(409,"Cloud job in progress; retry later.")
                try:
                    if special:
                        try:
                            result=execute_job(jobs[self.path])
                        except Exception as exc:
                            print("Cloud job not confirmed:",type(exc).__name__,flush=True)
                            return self.send(503,"Cloud job not confirmed; check Render logs.")
                        return self.send(200,result)
                    return super().forward(method)
                finally:
                    lock.release()
        # Health uses the inherited do_GET fast path, independent of the work lock.
        return ThreadingHTTPServer(address,Public,*args,**kwargs)
    f.HTTPServer=server_factory
    print("Cloud jobs v3: isolated result and grading commits; responsive health checks; fixture source paused.",flush=True)
    f.serve()


def selftest():
    assert set(SCOPE)==set(WRITES)
    assert SCOPE["results"]==(RESULTS,)
    assert WRITES["grade-v3"]==V3 and WRITES["grade-v4"]==V4
    assert all(WRITES[j] in SCOPE[j] for j in SCOPE)
    assert "/cloud-cycle" not in WORKFLOW
    assert "run_job results" in WORKFLOW
    assert 'AUTO_REFRESH_ENABLED' in WORKFLOW
    print("PASS: independent job scopes, grade-only policy, and workflow paths.")
    print("Live Render/Neon test required.")

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    m.add_argument("--serve",action="store_true")
    m.add_argument("--install-workflow",action="store_true")
    m.add_argument("--self-test",action="store_true")
    m.add_argument("--job-child",choices=tuple(SCOPE))
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.install_workflow:install_workflow()
    elif a.serve:serve()
    else:child(a.job_child)
