"""V9: automatic prior-day historical score refresh and read-only freshness report.

Uses the installed refresh_history_safe importer; does not alter model formulas,
existing predictions, fixtures, odds, or grades. The existing Neon gateway
commits the master database and audit together. No Dino credits are consumed.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime, timedelta, timezone
from html import escape
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB = DATA / "real_football.db"
UTC = timezone.utc
WAT = timezone(timedelta(hours=1))
JOB = "history"
PREFIX = "CLOUD_HISTORY_V9:"
AUDIT = "history_refresh_audit_v9"
SCHEMA = f"""CREATE TABLE IF NOT EXISTS {AUDIT}(
    cutoff TEXT PRIMARY KEY, checked_utc TEXT NOT NULL,
    report TEXT NOT NULL, evidence TEXT NOT NULL)"""
PROTECTED = ("fixtures", "odds", "predictions_log", "paper_predictions")


def open_db(path, mode):
    return sqlite3.connect(path.resolve().as_uri()+"?mode="+mode, uri=True, timeout=15)


def latest(c, day=None):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (AUDIT,)).fetchone():
        return None
    if day is None:
        row = c.execute(f"SELECT report FROM {AUDIT} ORDER BY cutoff DESC LIMIT 1").fetchone()
    else:
        row = c.execute(f"SELECT report FROM {AUDIT} WHERE cutoff=?", (day,)).fetchone()
    return json.loads(row[0]) if row else None


def checked_download(url):
    import requests
    # Official source only; do not use arbitrary redirects or expose secrets.
    if not re.fullmatch(r"https://football-data\.co\.uk/mmz4281/\d{4}/data\.zip", url):
        raise ValueError("Unexpected history source URL")
    parts, size = [], 0
    with requests.get(url, stream=True, timeout=(8, 20), allow_redirects=False) as r:
        if r.status_code != 200:
            raise ValueError("History source HTTP "+str(r.status_code))
        for part in r.iter_content(65536):
            size += len(part)
            if size > 20_000_000:
                raise ValueError("History archive exceeds limit")
            parts.append(part)
    return b"".join(parts)


def protect(c, refresh):
    # Protect the full content, rather than just row counts.
    return {t:refresh.digest(refresh.stable(c.execute(
        f"SELECT * FROM {t} ORDER BY "+("event_id" if t=="fixtures" else "id")).fetchall()))
        for t in PROTECTED}


def validated_files(refresh, blob, divisions):
    files = refresh.archive_files(blob, divisions)
    if sum(map(len, files.values())) > 40_000_000:
        raise ValueError("CSV batch exceeds limit")
    for div, raw in files.items():
        try:
            decoded = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            decoded = raw.decode("cp1252")
        header = next(csv.reader(io.StringIO(decoded, newline="")), [])
        if any(header.count(k) != 1 for k in refresh.REQUIRED):
            raise ValueError(div+": missing or duplicate required header")
    return files


def refresh_history(db, stamp, downloader=checked_download, divisions=None, clock=None):
    import refresh_history_safe as safe
    from src import model, fixture_identity
    from src.history_csv import DIVISION_NAMES
    from src.team_aliases import resolve_fdcouk_team
    from src.fixture_identity import canonical_history_team
    if model.MODEL_VERSION != "hybrid_v2":
        raise RuntimeError("Expected installed Hybrid V2")
    if stamp.tzinfo is None:
        raise ValueError("UTC timestamp required")
    cutoff = stamp.astimezone(UTC).date()
    day = cutoff.isoformat()
    clock = clock or (lambda:datetime.now(UTC))
    divisions = DIVISION_NAMES if divisions is None else divisions
    supported = {v for m in fixture_identity.COUNTRY_LEAGUES.values() for v in m.values()}
    if not set(divisions.values()) <= supported:
        raise ValueError("Unmapped competition")
    with closing(open_db(db,"ro")) as c:
        prev = latest(c, day)
        if prev is not None:
            return {"status":"cooldown","reason":"Daily history check already recorded",
                    "cutoff":day,"previous_outcome":prev["outcome"],"new_matches":0,
                    "dino_credits":0,"last_check_utc":prev["checked_utc"]}
    season, *_ = safe.season_for(cutoff)
    url = f"{safe.BASE}/{season}/data.zip"
    blob = downloader(url)
    files = validated_files(safe, blob, divisions)
    with closing(open_db(db,"rw")) as c, c:
        c.execute("BEGIN IMMEDIATE")
        # A second check ensures idempotence if another caller committed.
        prev = latest(c, day)
        if prev is not None:
            return {"status":"cooldown","reason":"Daily history already checked","cutoff":day,
                    "previous_outcome":prev["outcome"],"new_matches":0,"dino_credits":0}
        if c.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise ValueError("Master database integrity check failed")
        before = safe.counts(c)
        protection = protect(c, safe)
        p,e,s,r,u = safe.plan(c,files,divisions,resolve_fdcouk_team,canonical_history_team,cutoff)
        prior, audit = model._load_prior_rows(c,canonical_history_team,supported,cutoff)
        if clock().astimezone(UTC).date() != cutoff:
            raise RuntimeError("UTC day changed during import; retry")
        # Unknown names hold the entire batch, preserving the original importer gate.
        held = bool(u)
        if not held:
            c.executemany(safe.INSERT,p)
        n = 0 if held else len(p)
        after = safe.counts(c)
        if after != {**before,"team_matches":before["team_matches"]+n} or protect(c,safe)!=protection:
            raise RuntimeError("Protected data changed")
        newprior,newaudit = model._load_prior_rows(c,canonical_history_team,supported,cutoff)
        expected = sorted(prior+[
            (safe.day_of(t),comp,canonical_history_team(comp,h),canonical_history_team(comp,a),hg,ag)
            for _,comp,h,a,hg,ag,t,_ in ([] if held else p)],key=lambda x:x[:4])
        if newprior != expected or newaudit != audit:
            raise RuntimeError("Unexpected training history changes")
        checked = clock().astimezone(UTC)
        if checked.date()!=cutoff:
            raise RuntimeError("UTC day changed during import; retry")
        report = {"status":"cooldown" if held else "ok",
            "outcome":"held" if held else ("imported" if n else "unchanged"),
            "reason":"Unknown canonical names require review" if held else ("Prior-day scores appended" if n else "No new prior-day scores"),
            "checked_utc":checked.isoformat(),"cutoff":day,"source_url":url,
            "archive_sha256":safe.digest(blob),"new_matches":n,"candidate_matches":len(p),
            "history_rows":after["team_matches"],"model_eligible_rows":len(newprior),
            "leagues_checked":len(divisions),"source_counts":s,
            "league_reports":r,"unreviewed_names":u,"dino_credits":0}
        # Store compact row evidence and source hash, not every full source ZIP.
        c.execute(SCHEMA)
        c.execute(f"INSERT INTO {AUDIT} VALUES (?,?,?,?)",
                  (day,checked.isoformat(),safe.stable(report).decode(),safe.stable(e).decode()))
        if c.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise RuntimeError("Post-import database integrity failed")
    # Parent gateway commits the SQLite snapshot atomically in Neon.
    return {k:report[k] for k in ("status","outcome","reason","checked_utc","cutoff","new_matches",
                                   "candidate_matches","history_rows","leagues_checked","dino_credits")} | {
        "unknown_names":len(u),"archive_sha256":report["archive_sha256"]}


def history_panel(db, stamp):
    """Descriptive score evidence; no selection, promotion or model fitting."""
    import football_cloud_insights_v6 as ui
    from src import model
    from src.history_csv import DIVISION_NAMES
    from src.fixture_identity import canonical_history_team
    day = stamp.astimezone(UTC).date()
    comps = set(DIVISION_NAMES.values())
    with closing(open_db(db,"ro")) as c:
        last = latest(c)
        rows, audit = model._load_prior_rows(c,canonical_history_team,comps,day)
    leagues = defaultdict(list)
    for d,comp,h,a,hg,ag in rows:
        leagues[comp].append((d,h,a,hg,ag))
    out='<section><h2>Historical score intelligence · V9</h2>'
    if last is None:
        out+='<p class="notice">No completed V9 history check yet. Existing training scores are retained.</p>'
    else:
        out+='<p>Last completed check: '+escape(last["checked_utc"])+' UTC · '+escape(last["outcome"])+             ' · New scores: '+str(last["new_matches"])+' · '+str(last["leagues_checked"])+' leagues checked.</p>'
        out+='<p class="muted">Source: Football-Data.co.uk · Archive SHA-256: '+escape(last["archive_sha256"])+'</p>'
        if last["outcome"]=="held":
            out+='<p class="notice">Import held: unknown team names need identity review. No scores added.</p>'
            out+=ui.table(["Competition","Unreviewed name"],last.get("unreviewed_names",[]))
    out+='<p class="muted">Prior-day, canonical history only. Recent window: 90 complete UTC calendar days. O1.5 and low-score rates describe past scores, not forecasts. Source updates may lag; this is not an independent result verification.</p>'
    data=[]
    team_history=defaultdict(list)
    for d,comp,h,a,hg,ag in rows:
        team_history[(comp,h)].append((d,hg,ag))
        team_history[(comp,a)].append((d,ag,hg))
    for comp in sorted(comps):
        group=leagues[comp]
        recent=[x for x in group if x[0]>=day-timedelta(days=90)]
        n=len(recent)
        low=Counter((h,a) for _,_,_,h,a in recent if h+a<2)
        newest=max((x[0] for x in group),default=None)
        data.append((comp,len(group),newest.isoformat() if newest else "—",
                     (day-newest).days if newest else "—",n,
                     ui.pct((n-sum(low.values()))/n if n else None),
                     low[(0,0)],low[(1,0)],low[(0,1)]))
    out+=ui.table(["Competition","All model rows","Latest score date","Age (days)","Recent N",
                   "Recent O1.5","0-0","1-0","0-1"],data)
    # Each team row is descriptive, in alphabetical order, not a ranking or pick.
    form=[]
    for (comp,team),matches in sorted(team_history.items()):
        # Historical CSV dates are not exact kickoff times. Do not arbitrarily
        # split same-day matches across the last-ten boundary.
        scores=sorted(matches,key=lambda x:x[0],reverse=True)
        if len(scores)<10:
            continue
        boundary=scores[9][0]
        recent=[x for x in scores if x[0]>=boundary and x[0]>=day-timedelta(days=90)]
        if len(recent)<10:
            continue
        lows=sum(1 for _,gf,ga in recent if gf+ga<2)
        form.append((comp,team,len(recent),recent[0][0].isoformat(),
                     sum(x[1] for x in recent),sum(x[2] for x in recent),
                     lows,ui.pct(lows/len(recent))))
    out+='<details><summary>Recent team scoring history</summary><p class="muted">At least ten prior matches in 90 days; includes every match tied on the tenth match date. Goals for/against and under-1.5 frequency are descriptive, not exclusion or promotion rules.</p>'
    out+=ui.table(["Competition","Team","Matches","Last score","Goals for","Goals against","U1.5 count","U1.5 rate"],form)+'</details>'
    if audit:
        out+='<p class="muted">Excluded history rows: '+escape(str(dict(audit)))+'</p>'
    return out+'</section>'


def child():
    if os.getenv("RENDER","").lower()!="true" or not (DATA/".neon-cloud-cache-v1").is_file():
        raise RuntimeError("Cloud-only history job")
    try:
        report=refresh_history(DB,datetime.now(UTC))
    except Exception as exc:
        # The importer diagnostics identify the bad evidence; never return passwords or DSNs.
        if isinstance(exc,(ValueError,RuntimeError,sqlite3.DatabaseError,zipfile.BadZipFile)):
            reason=str(exc)[:350] if isinstance(exc,ValueError) else type(exc).__name__
        else:
            reason=type(exc).__name__
        report={"status":"failed","reason":reason}
    print(PREFIX+json.dumps(report,sort_keys=True),flush=True)


def run_history():
    try:
        p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--history-child"],
            cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            timeout=85,encoding="utf-8",errors="replace")
        lines=[x[len(PREFIX):] for x in p.stdout.splitlines() if x.startswith(PREFIX)]
        if p.returncode or len(lines)!=1:
            raise RuntimeError("History subprocess failed")
        report=json.loads(lines[0])
        if not isinstance(report,dict):
            raise ValueError("Invalid history job response")
        return report
    except Exception as exc:
        return {"status":"failed","reason":type(exc).__name__}


def serve():
    import football_cloud_jobs_v3 as jobs
    import football_cloud_credit_v7 as credit
    import football_cloud_insights_v6 as ui
    jobs.SCOPE[JOB]=(jobs.MAIN,)
    jobs.WRITES[JOB]=jobs.MAIN
    original=jobs.run_child
    jobs.run_child=lambda job:run_history() if job==JOB else original(job)
    old_page=ui.page
    def page(days):
        html=old_page(days)
        try:
            panel=history_panel(DB,datetime.now(UTC))
        except Exception as exc:
            print("V9 history panel unavailable:",type(exc).__name__,flush=True)
            panel='<section><h2>Historical score intelligence</h2><p class="notice">History report unavailable. Existing prediction report retained.</p></section>'
        return html.replace("</main>",panel+"</main>",1)
    ui.page=page
    print("V9: authenticated daily history refresh; V7 fixture coverage, V3/V4 recording and grading retained.",flush=True)
    credit.serve()


def patch_workflow(current):
    # Preserve existing workflow and run modes, only add an independent history job
    # before fixtures/recording so forecasts see committed historical scores.
    marker="            if run_job fixtures; then"
    history="            run_job history || failed=1"
    if history in current:
        if current.count(history)!=1 or history+"\n"+marker not in current:
            raise ValueError("Existing history job placement differs")
        return current
    if current.count(marker)!=1 or current.count("timeout-minutes: 25")!=1 or not all(
        x in current for x in ("football-cloud-refresh","run_job results || failed=1",
            "run_job record-v3","run_job record-v4","run_job grade-v3","run_job grade-v4",
            '"$ENGINE_URL/cloud-$job"','17 */6 * * *')):
        raise ValueError("Existing workflow differs; no changes. Send the YAML.")
    return current.replace(marker,history+"\n"+marker,1).replace("timeout-minutes: 25","timeout-minutes: 29",1)


def install_workflow():
    path=ROOT/".github"/"workflows"/"football-auto-refresh.yml"
    old=path.read_text(encoding="utf-8")
    new=patch_workflow(old)
    if old==new:
        print("V9 workflow already installed.")
        return
    # Keep backups outside tracked workflow directory. Never overwrite an older backup.
    backup=ROOT/"data"/"football-auto-refresh.pre-v9.yml"
    backup.parent.mkdir(parents=True,exist_ok=True)
    if backup.exists() and backup.read_text(encoding="utf-8")!=old:
        raise RuntimeError("Existing workflow backup differs; no changes")
    backup.write_text(old,encoding="utf-8")
    tmp=path.with_suffix(".v9.tmp")
    tmp.write_text(new,encoding="utf-8")
    tmp.replace(path)
    print("Workflow updated:",path.relative_to(ROOT))


def selftest():
    import refresh_history_safe as safe
    from src.db import SCHEMA as CORE
    from src.fixture_identity import canonical_history_team
    from src.team_aliases import resolve_fdcouk_team
    safe.self_test()
    base="Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\nE0,01/12/26,Arsenal,Chelsea,2,0,H\n"
    new="E0,13/12/26,Chelsea,Arsenal,1,1,D\n"
    today="E0,14/12/26,Arsenal,Chelsea,1,0,H\n"
    def archive(s):
        b=io.BytesIO()
        with zipfile.ZipFile(b,"w") as z:
            z.writestr("E0.csv",s)
        return b.getvalue()
    stamp=datetime(2026,12,14,12,tzinfo=UTC)
    div={"E0":"Premier League"}
    with tempfile.TemporaryDirectory() as td:
        db=Path(td)/"test.db"
        with closing(sqlite3.connect(db)) as c,c:
            c.executescript(CORE)
            for table in ("predictions_log","paper_predictions"):
                c.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, body TEXT)")
                c.execute(f"INSERT INTO {table} VALUES (1,'protected')")
            c.execute(safe.INSERT,("old","Premier League",resolve_fdcouk_team("Arsenal"),
                       resolve_fdcouk_team("Chelsea"),2,0,"2026-12-01T00:00:00",safe.SOURCE))
        def run(s,t=stamp):
            return refresh_history(db,t,lambda _:archive(s),div,lambda:t)
        r=run(base+new+today)
        assert r["new_matches"]==1 and r["outcome"]=="imported",r
        # A repeat must never redownload.
        r=refresh_history(db,stamp,lambda _:(_ for _ in ()).throw(AssertionError("Redownload")),div,lambda:stamp)
        assert r["status"]=="cooldown"
        t=stamp+timedelta(days=1)
        try:
            run(base.replace("2,0,H","3,0,H")+new,t)
        except ValueError:
            pass
        else:
            raise AssertionError("Conflicting archive accepted")
        with closing(open_db(db,"ro")) as c:
            assert latest(c)["cutoff"]=="2026-12-14"
            assert safe.counts(c)["team_matches"]==2
        r=run(base+new+today+"E0,12/12/26,Arsenal,Unknown FC,1,2,A\n",t)
        assert r["outcome"]=="held" and r["new_matches"]==0
        with closing(open_db(db,"ro")) as c:
            assert safe.counts(c)=={"team_matches":2,"predictions_log":1,"paper_predictions":1}
            assert latest(c)["unreviewed_names"]
        html=history_panel(db,t)
        assert "History" in html or "Historical" in html
        assert "Unknown FC" in html or "unknown fc" in html
        assert "Import held" in html
    try:
        import football_cloud_jobs_v3 as jobs
        import football_cloud_record_v5 as record
        before=record.workflow_v5(record.workflow_v4(jobs.WORKFLOW))
    except ModuleNotFoundError as exc:
        if exc.name!="football_cloud_jobs_v3":
            raise
        before='football-cloud-refresh\n17 */6 * * *\ntimeout-minutes: 25\n"$ENGINE_URL/cloud-$job"\nrun_job results || failed=1\n            if run_job fixtures; then\nrun_job record-v3\nrun_job record-v4\nrun_job grade-v3\nrun_job grade-v4\n'
    after=patch_workflow(before)
    assert after.count("run_job history || failed=1")==1 and patch_workflow(after)==after
    assert "timeout-minutes: 29" in after and "17 */6 * * *" in after
    print("PASS: prior-day import, protected data, daily idempotence, conflict rollback, unknown-name hold, history report and workflow patch.")
    print("Live source download, Render and Neon need deployment verification.")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    m=p.add_mutually_exclusive_group(required=True)
    for flag in ("serve","history-child","install-workflow","self-test"):
        m.add_argument("--"+flag,action="store_true")
    a=p.parse_args()
    if a.self_test:selftest()
    elif a.install_workflow:install_workflow()
    elif a.history_child:child()
    else:serve()
