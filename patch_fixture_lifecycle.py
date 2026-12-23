"""Preview-first fixture lifecycle patch. Run from project root."""
import argparse
import ast
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MARK = '# fixture lifecycle v1'

def once(s, a, b):
    if s.count(a) != 1:
        raise RuntimeError('Missing or ambiguous source anchor: '+repr(a[:100]))
    return s.replace(a,b,1)

def propose(c,m):
    if MARK in c or MARK in m:
        if MARK in c and MARK in m: return c,m
        raise RuntimeError('Partial patch detected')
    c=once(c,'    lo, hi = local_day_window_utc(day_offset)\n\n    saved = 0','''    # fixture lifecycle v1
    if not isinstance(events, (list, tuple)) or not events or any(not isinstance(raw, dict) for raw in events):
        raise RuntimeError("Empty or malformed provider response; collection aborted")
    lo, hi = local_day_window_utc(day_offset)
    now_utc = datetime.now(timezone.utc)
    accepted_ids = set()
    seen_ids = set()
    stale = 0

    saved = 0''')
    c=once(c,'''            if not x["is_prematch"]:
                skipped_status += 1
                continue''','''            if x["event_id"] in seen_ids:
                raise RuntimeError("Duplicate provider event ID; collection aborted")
            seen_ids.add(x["event_id"])
            if not x["is_prematch"]:
                skipped_status += 1
                stale += con.execute(
                    "UPDATE fixtures SET status='stale' WHERE event_id=? AND status='not start'",
                    (x["event_id"],)).rowcount
                continue''')
    c=once(c,'            if not (lo <= start < hi):','            if not (max(lo, now_utc) <= start < hi):')
    c=once(c,'''            saved += 1

    skipped =''','''            saved += 1
            accepted_ids.add(x["event_id"])

        if not seen_ids:
            raise RuntimeError("No usable provider events; collection aborted")
        # Quarantine missing in-scope events; preserve other days and old snapshots.
        rows = con.execute("""
            SELECT event_id FROM fixtures WHERE status='not start' AND (
                julianday(kickoff_utc) IS NULL OR
                julianday(kickoff_utc)<=julianday(?) OR
                (julianday(kickoff_utc)>=julianday(?) AND julianday(kickoff_utc)<julianday(?)))
        """, (now_utc.isoformat(), lo.isoformat(), hi.isoformat())).fetchall()
        for (event_id,) in rows:
            if event_id not in accepted_ids:
                stale += con.execute(
                    "UPDATE fixtures SET status='stale' WHERE event_id=? AND status='not start'",
                    (event_id,)).rowcount

    skipped =''')
    c=once(c,'        "purged": purged,','        "purged": purged,\n        "stale": stale,')
    m=once(m,'''    with connect() as con:
        fixtures = con.execute("""
            SELECT event_id, competition, home_team, away_team, raw_json
            FROM fixtures
            WHERE status='not start'
        """).fetchall()''','''    # fixture lifecycle v1
    from os import environ
    max_age = int(environ.get("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES", "30"))
    if not 1 <= max_age <= 1440:
        raise ValueError("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES must be 1..1440")
    with connect() as con:
        fixtures = con.execute("""
            SELECT event_id, competition, home_team, away_team, raw_json
            FROM fixtures
            WHERE status='not start'
              AND julianday(kickoff_utc)>julianday('now')
              AND julianday(updated_at) BETWEEN julianday('now', ?) AND julianday('now')
        """, (f"-{max_age} minutes",)).fetchall()''')
    return c,m

def tests(c,m):
    con=sqlite3.connect(':memory:')
    con.executescript('''CREATE TABLE fixtures(event_id TEXT PRIMARY KEY,competition TEXT,home_team TEXT,away_team TEXT,kickoff_utc TEXT,status TEXT,raw_json TEXT,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE odds(event_id TEXT,market TEXT,selection TEXT,odds REAL,captured_at TEXT,PRIMARY KEY(event_id,market,selection));''')
    now=datetime.now(timezone.utc); kickoff=now+timedelta(hours=3)
    lo=now+timedelta(minutes=1); hi=now+timedelta(days=1)
    def add(eid,when=kickoff,age=5):
        stamp=(now-timedelta(minutes=age)).strftime('%Y-%m-%d %H:%M:%S')
        con.execute('INSERT INTO fixtures VALUES(?,?,?,?,?,?,?,?)',(eid,'League','A','B',when.isoformat() if hasattr(when,'isoformat') else when,'not start','{}',stamp))
        con.execute('INSERT INTO odds VALUES(?,?,?,?,?)',(eid,'1X2','Home',2.,stamp))
    add('fresh');add('missing');add('otherday',now+timedelta(days=2));add('expired',now-timedelta(minutes=2));add('rejected',now+timedelta(days=2));con.commit()
    def raw(eid,active=True):
        return dict(event_id=eid,home='A',away='B',competition='League',kickoff=kickoff.isoformat(),is_prematch=active,status='not start' if active else 'finished',raw='{}',markets=[])
    class Client:
        events=[raw('fresh'),raw('rejected',False)]
        def upcoming(self): return self.events
    env=dict(datetime=datetime,timedelta=timedelta,timezone=timezone,SportyBetClient=Client,normalize=lambda x:x,odds_rows=lambda eid,markets:[(eid,'1X2','Home',1.9)],connect=lambda:con,local_day_window_utc=lambda d:(lo,hi))
    tree=ast.Module(body=[n for n in ast.parse(c).body if isinstance(n,ast.FunctionDef) and n.name in {'collect','_purge_expired_fixtures','_ensure_predictions_log'}],type_ignores=[])
    exec(compile(tree,'<test>','exec'),env)
    collect=env['collect']; statuses=lambda:dict(con.execute('SELECT event_id,status FROM fixtures'))
    r=collect(0); assert r['saved']==1 and r['stale']==3,r
    assert statuses()=={'fresh':'not start','missing':'stale','otherday':'not start','expired':'stale','rejected':'stale'},statuses()
    assert con.execute('SELECT COUNT(*) FROM odds').fetchone()[0]==5
    Client.events=[raw('missing'),raw('fresh')]; assert collect(0)['saved']==2 and statuses()['missing']=='not start'
    before=list(con.iterdump())
    for bad in ([],[None],[dict(raw('bad'),home=None)],[raw('fresh'),raw('fresh')]):
        Client.events=bad
        try: collect(0)
        except RuntimeError: pass
        else: raise AssertionError('Invalid batch accepted')
        assert list(con.iterdump())==before,'Invalid batch changed DB'
    add('old',age=31);add('future_stamp',age=-5);add('bad_date','invalid');add('old_kickoff',now-timedelta(seconds=10));con.commit()
    fn=next(n for n in ast.parse(m).body if isinstance(n,ast.FunctionDef) and n.name=='analyse')
    q=[n.value for n in ast.walk(fn) if isinstance(n,ast.Constant) and isinstance(n.value,str) and 'SELECT event_id, competition' in n.value]
    assert len(q)==1
    eligible={r[0] for r in con.execute(q[0],('-30 minutes',))};assert eligible=={'fresh','missing','otherday'},eligible
    con.close();print('Synthetic tests passed: scoped quarantine, explicit rejection, recovery, kickoff and freshness gates, malformed timestamps, invalid batches and rollback.')

def preview():
    age=int(os.environ.get('FIXTURE_SNAPSHOT_MAX_AGE_MINUTES','30'))
    if not 1<=age<=1440: raise ValueError('Snapshot max age must be 1..1440 minutes')
    db=ROOT/'data'/'real_football.db'
    with sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True) as con:
        print('UTC:',con.execute("SELECT datetime('now')").fetchone()[0]);print('Snapshot max age:',age,'minutes')
        rows=con.execute('''SELECT CASE WHEN status IS NULL OR status!='not start' THEN 'not prematch' WHEN julianday(kickoff_utc) IS NULL THEN 'invalid kickoff' WHEN julianday(kickoff_utc)<=julianday('now') THEN 'past kickoff' WHEN julianday(updated_at) IS NULL THEN 'invalid snapshot' WHEN julianday(updated_at)>julianday('now') THEN 'future snapshot' WHEN julianday(updated_at)<julianday('now',?) THEN 'snapshot too old' ELSE 'fresh upcoming' END,COUNT(*) FROM fixtures GROUP BY 1 ORDER BY 1''',(f'-{age} minutes',)).fetchall()
        print('Stored fixtures:',sum(n for _,n in rows))
        for k,n in rows: print(' ',k,n)
        for t in ('odds','team_matches','predictions_log'): print(t+':',con.execute('SELECT COUNT(*) FROM '+t).fetchone()[0])
        print('Preview is based on stored snapshots, not live availability.')

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--apply',action='store_true');args=p.parse_args()
    paths=[ROOT/'src'/'collector.py',ROOT/'src'/'model.py'];old=[p.read_bytes() for p in paths];txt=[b.decode('utf-8-sig').replace('\r\n','\n') for b in old];new=propose(*txt)
    for path,t in zip(paths,new):compile(t,str(path),'exec')
    tests(*new);preview()
    if tuple(txt)==new: print('Already patched; no changes.');return
    print('Files to change: collector.py, model.py')
    if not args.apply: print('PREVIEW ONLY: database and source unchanged.');return
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    for path,b in zip(paths,old):
        backup=path.with_name(path.name+'.bak_lifecycle_'+stamp);backup.write_bytes(b);print('Backup:',backup)
    if any(path.read_bytes()!=b for path,b in zip(paths,old)):raise RuntimeError('Source changed during preview')
    try:
        for path,t in zip(paths,new):
            tmp=path.with_name(path.name+'.lifecycle_tmp');tmp.write_bytes(t.encode('utf-8'));tmp.replace(path)
    except Exception:
        for path,b in zip(paths,old):path.write_bytes(b)
        raise
    print('APPLIED: source only. No network or database writes.')

if __name__=='__main__':main()
