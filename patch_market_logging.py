"""Preview-first repair for market lookup, logging and unsafe grading.
Run from the project root. No network access or database writes by this patch.
"""
import argparse
import ast
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sqlite3
import textwrap
import os
import tempfile
import math

MARKET = '''def _market_probability(con, event_id, market_kind):
    """De-vig only complete, exact full-time markets."""
    from math import isfinite
    if market_kind == "over15":
        market = "Over/Under"
        expected = {"Over 1.5", "Under 1.5"}
    elif market_kind == "1x2":
        market = "1X2"
        expected = {"Home", "Draw", "Away"}
    else:
        return {}
    rows = con.execute(
        "SELECT selection, odds FROM odds WHERE event_id=? AND market=?",
        (event_id, market),
    ).fetchall()
    relevant = {}
    for selection, odds in rows:
        if selection not in expected:
            continue
        if selection in relevant or odds is None or not isfinite(odds) or odds <= 1:
            return {}
        relevant[selection] = 1.0 / odds
    if set(relevant) != expected:
        return {}
    total = sum(relevant.values())
    return {key: value / total for key, value in relevant.items()}
'''

GRADE = '''def grade():
    """Grade only a verified event ID with a known kickoff and final score."""
    from datetime import datetime, timezone
    def utc(value):
        if not value:
            return None
        try:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
        except (ValueError, TypeError, AttributeError):
            return None

    n_hit = n_miss = n_unresolved = 0
    now = datetime.now(timezone.utc)
    with connect() as con:
        rows = con.execute("""
            SELECT id, event_id, market, selection, kickoff_utc, created_at
            FROM predictions_log WHERE result IS NULL
        """).fetchall()
        for pid, event_id, market, selection, kickoff, created_at in rows:
            start, created = utc(kickoff), utc(created_at)
            if not event_id or start is None or created is None or not (created < start < now):
                n_unresolved += 1
                continue
            matches = con.execute("""
                SELECT home_goals, away_goals, kickoff_utc FROM team_matches
                WHERE event_id=?
            """, (event_id,)).fetchall()
            if len(matches) != 1:
                n_unresolved += 1
                continue
            hg, ag, result_kickoff = matches[0]
            if utc(result_kickoff) != start or not isinstance(hg, int) or not isinstance(ag, int) or min(hg, ag) < 0:
                n_unresolved += 1
                continue
            won = _selection_won(market, selection, hg, ag)
            if won is None:
                n_unresolved += 1
                continue
            con.execute("UPDATE predictions_log SET result=? WHERE id=? AND result IS NULL",
                        ("win" if won else "loss", pid))
            n_hit += int(bool(won))
            n_miss += int(not won)
    console.print(Panel(
        f"Total unresolved: {len(rows)}\\n"
        f"Won:              {n_hit}\\n"
        f"Lost:             {n_miss}\\n"
        f"Still unresolved: {n_unresolved}",
        title="Grade summary (strict event ID)",
    ))
'''


def function_span(source, name):
    nodes = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == name]
    if len(nodes) != 1:
        raise ValueError(f"Expected one function {name}, found {len(nodes)}")
    n = nodes[0]
    lines = source.splitlines(keepends=True)
    return sum(map(len, lines[:n.lineno-1])), sum(map(len, lines[:n.end_lineno]))


def replace_function(source, name, replacement, required):
    a, b = function_span(source, name)
    old = source[a:b]
    if old.strip() == replacement.strip():
        return source
    if any(token not in old for token in required):
        raise ValueError(f"Unexpected implementation of {name}; no files changed")
    return source[:a] + replacement + source[b:]


def patch_logger(source):
    a,b = function_span(source, 'log_predictions')
    old = source[a:b]
    if '# strict kickoff lookup' in old:
        return source
    anchor = '    for leg in legs:\n'
    value = '            None,\n            slip_kind,'
    if old.count(anchor) != 1 or old.count(value) != 1 or 'INSERT INTO predictions_log' not in old:
        raise ValueError('Unexpected log_predictions implementation; no files changed')
    new = old.replace(anchor, anchor + '''        # strict kickoff lookup: the fixture table is the authority
        row = con.execute("SELECT kickoff_utc FROM fixtures WHERE event_id=?",
                          (leg.get("event_id"),)).fetchone()
        kickoff = row[0] if row else None
''').replace(value, '            kickoff,\n            slip_kind,')
    return source[:a] + new + source[b:]


def load_function(source, name, namespace):
    a,b = function_span(source,name)
    exec(compile(source[a:b], '<test>', 'exec'), namespace)
    return namespace[name]


def self_test(patched):
    market = load_function(patched['model.py'], '_market_probability', {})
    with sqlite3.connect(':memory:') as c:
        c.execute('CREATE TABLE odds(event_id,market,selection,odds REAL)')
        c.executemany('INSERT INTO odds VALUES(?,?,?,?)', [
            ('a','Over/Under','Over 1.5',1.5),('a','Over/Under','Under 1.5',3),
            ('a','Over/Under','Over 2.5',9),('a','1X2','Home',2),('a','1X2','Draw',4),('a','1X2','Away',4),
            ('b','Over/Under','Over 1.5',1.2)])
        assert math.isclose(market(c,'a','over15')['Over 1.5'], 2/3)
        assert math.isclose(sum(market(c,'a','1x2').values()),1)
        assert market(c,'b','over15') == {}
        c.execute("INSERT INTO odds VALUES('a','Over/Under','Over 1.5',1.8)")
        assert market(c,'a','over15') == {}
        ensure = load_function(patched['collector.py'],'_ensure_predictions_log',{})
        logger = load_function(patched['collector.py'],'log_predictions',{'_ensure_predictions_log':ensure})
        c.execute('CREATE TABLE fixtures(event_id,kickoff_utc)')
        c.execute("INSERT INTO fixtures VALUES('a','2025-01-01T15:00:00+00:00')")
        logger(c,[{'event_id':'a','market':'over15','selection':'Over 1.5','probability':.7}], 'test')
        assert c.execute('SELECT kickoff_utc FROM predictions_log').fetchone()[0] == '2025-01-01T15:00:00+00:00'
        c.execute("UPDATE predictions_log SET created_at='2024-12-31 12:00:00'")
        logger(c,[{'event_id':'b','market':'over15','selection':'Over 1.5','probability':.7}], 'test')
        c.execute('CREATE TABLE team_matches(event_id,home_goals INTEGER,away_goals INTEGER,kickoff_utc)')
        c.execute("INSERT INTO team_matches VALUES('a',2,0,'2025-01-01T15:00:00Z')")
        c.execute("INSERT INTO team_matches VALUES('b',2,0,'2025-01-01T15:00:00Z')")
        class Quiet:
            def print(self,*args): pass
        grader = load_function(patched['cli.py'],'grade',{'connect':lambda:c, 'console':Quiet(), 'Panel':lambda *a,**k:None,'_selection_won':lambda m,s,h,a:h+a>=2})
        grader()
        assert c.execute('SELECT result FROM predictions_log ORDER BY id').fetchall() == [('win',),(None,)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    root=Path(__file__).resolve().parent
    paths={name:root/'src'/name for name in ('model.py','collector.py','cli.py')}
    originals={name:p.read_bytes() for name,p in paths.items()}
    src={name:b.decode('utf-8-sig').replace('\r\n','\n') for name,b in originals.items()}
    patched={
        'model.py':replace_function(src['model.py'],'_market_probability',MARKET,["LIKE '%Over/Under 1.5%'", "LIKE '%1X2%'"]),
        'collector.py':patch_logger(src['collector.py']),
        'cli.py':replace_function(src['cli.py'],'grade',GRADE,['ORDER BY kickoff_utc DESC LIMIT 1','WHERE home_team=? AND away_team=?']),
    }
    for name,source in patched.items(): compile(source,name,'exec')
    self_test(patched)
    print('Synthetic tests passed: exact complete markets, missing and duplicate outcomes, kickoff logging, strict grading.')
    db=root/'data'/'real_football.db'
    market=load_function(patched['model.py'],'_market_probability',{})
    with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as c:
        ids=[r[0] for r in c.execute("SELECT event_id FROM fixtures WHERE status='not start'")]
        print('Prematch fixtures:',len(ids))
        for k in ('over15','1x2'):
            print('Complete',k,'markets:',sum(bool(market(c,e,k)) for e in ids))
        print('Historical matches:',c.execute('SELECT count(*) FROM team_matches').fetchone()[0])
        print('Logs missing kickoff:',c.execute('SELECT count(*) FROM predictions_log WHERE kickoff_utc IS NULL').fetchone()[0])
        print('Missing kickoff logs with matching current fixture:',c.execute('''SELECT count(*) FROM predictions_log p JOIN fixtures f ON p.event_id=f.event_id WHERE p.kickoff_utc IS NULL AND f.kickoff_utc IS NOT NULL''').fetchone()[0])
        print('Existing logs with exact historical event IDs:',c.execute('SELECT count(*) FROM predictions_log p WHERE EXISTS (SELECT 1 FROM team_matches t WHERE t.event_id=p.event_id)').fetchone()[0])
    changed=[name for name in src if src[name]!=patched[name]]
    print('Files to change:',', '.join(changed) or 'none (already patched)')
    if not args.apply:
        print('PREVIEW ONLY: no database or source changes.')
        return
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    backups={}
    written=[]
    try:
        for name in changed:
            if paths[name].read_bytes()!=originals[name]: raise RuntimeError('Source changed during preview')
            backup=paths[name].with_name(name+'.bak_market_logging_'+stamp)
            shutil.copy2(paths[name],backup)
            backups[name]=backup
        for name in changed:
            p=paths[name]
            data=patched[name].encode('utf-8')
            if originals[name].startswith(b'\xef\xbb\xbf'): data=b'\xef\xbb\xbf'+data
            with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:
                tmp=Path(f.name); f.write(data)
            try:
                os.replace(tmp,p)
                written.append(name)
            finally:
                if tmp.exists(): tmp.unlink()
    except Exception:
        for name in written: shutil.copy2(backups[name],paths[name])
        raise
    for name,b in backups.items(): print('Backup:',b)
    print('APPLIED: source only. Existing logs unchanged. No network requests.')

if __name__=='__main__':
    main()
