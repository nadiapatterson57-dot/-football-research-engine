"""Controlled paper-only daily workflow. Default is an offline plan.
--run downloads history evidence, stops on new rows, otherwise refreshes fixtures,
records first observations, audits results and prints a dashboard summary.
No automatic history import, grade approval, booking or Telegram operations.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'real_football.db'
BATCHES = ROOT / 'data' / 'history_batches'
REQUIRED = ('refresh_history_safe.py', 'import_verified_history.py',
            'paper_predictions.py', 'audit_paper_results.py',
            'grade_paper_results.py', 'paper_dashboard.py',
            'src/collector.py', 'src/model.py', 'src/fixture_identity.py',
            'src/team_aliases.py', 'src/history_csv.py')
COLLECT = ("from src.collector import collect; r=collect(); print(r); "
           "assert r['saved'] > 0 and r['skipped_bad'] == 0, "
           "'Collection did not produce a nonempty clean snapshot; stop'")

class Stop(Exception):
    pass

def preflight():
    missing = [p for p in REQUIRED if not (ROOT / p).is_file()]
    if missing or not DB.is_file():
        raise Stop('Missing required scripts/database: ' + ', '.join(missing + ([] if DB.is_file() else [str(DB)])))
    with closing(sqlite3.connect(DB.resolve().as_uri() + '?mode=ro', uri=True, timeout=15)) as c:
        if c.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise Stop('Database quick_check failed')
        for table in ('team_matches','predictions_log','paper_predictions'):
            print(table + ':', c.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0])

@contextmanager
def lock(path):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise Stop(f'Workflow lock exists: {path}. Check that no workflow is running before manually removing a stale lock.')
    try:
        with os.fdopen(fd,'w') as f:
            f.write(str(os.getpid()) + '\n')
        yield
    finally:
        path.unlink()

def run_child(label, args):
    print('\n=== ' + label + ' ===', flush=True)
    env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1', PYTHONDONTWRITEBYTECODE='1')
    # Capture stdout only; stderr remains visible. No shell, no arbitrary commands.
    p = subprocess.Popen([sys.executable, *args], cwd=ROOT, env=env,
                         stdout=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
    lines = []
    try:
        for line in p.stdout:
            print(line, end='', flush=True)
            lines.append(line)
        rc = p.wait()
    except BaseException:
        p.terminate()
        try: p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill(); p.wait()
        raise
    finally:
        p.stdout.close()
    if rc != 0:
        raise Stop(f'{label} failed (exit {rc}); subsequent steps skipped. Earlier successful writes may remain.')
    return ''.join(lines)

def audited_batch(output, batches):
    ids = re.findall(r'^Batch ID: ([0-9]{8}_[0-9]{6}_[0-9]{6})\s*\|', output, flags=re.M)
    if len(ids) != 1:
        raise Stop('Expected exactly one audited batch ID')
    bid = ids[0]
    folder = batches / bid
    manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('batch_id') != bid or manifest.get('archive_sha256') != hashlib.sha256((folder/'source.zip').read_bytes()).hexdigest():
        raise Stop('Batch identity or archive hash mismatch')
    new = manifest.get('new_rows'); unfamiliar = manifest.get('new_canonical_names')
    if not isinstance(new,list) or not isinstance(unfamiliar,list):
        raise Stop('Missing or malformed manifest review fields')
    return bid, len(new), unfamiliar

def workflow(run, batches):
    output = run('Historical refresh preview', ['refresh_history_safe.py'])
    bid, count, unfamiliar = audited_batch(output, batches)
    print(f'Audited batch: {bid} | new rows: {count} | unfamiliar canonical names: {len(unfamiliar)}')
    if count or unfamiliar:
        print('REVIEW REQUIRED: no fixture refresh or prediction recording performed by this workflow.')
        print('Review the full historical preview and manifest before any separate import.')
        if count and not unfamiliar:
            print('After review only: python refresh_history_safe.py --apply ' + bid)
        print('Then rerun the workflow using --run. No automatic import or grades.')
        return 2
    # Validate the exact batch with the existing auditor before any collection/recording.
    run('Archive-backed result audit', ['audit_paper_results.py','--batch',bid])
    run('Fixture collection', ['-c', COLLECT])
    run('Record first paper observations', ['paper_predictions.py','--record'])
    run('Grading preview (no approvals)', ['grade_paper_results.py','--batch',bid])
    run('Performance summary', ['paper_dashboard.py'])
    print('\nCOMPLETE: paper-only cycle. No historical import, grade approval, booking or Telegram commands executed.')
    return 0

def self_test():
    with TemporaryDirectory() as tmp:
        b = Path(tmp); bid='20261214_212452_998518'; d=b/bid; d.mkdir()
        (d/'source.zip').write_bytes(b'fake archive for orchestrator unit tests')
        manifest={'batch_id':bid,'archive_sha256':hashlib.sha256((d/'source.zip').read_bytes()).hexdigest(), 'new_rows':[], 'new_canonical_names':[]}
        def write(): (d/'manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
        write(); calls=[]
        def fake(label,args):
            calls.append(args)
            return 'Batch ID: '+bid+' | Evidence archive: x\n' if args==['refresh_history_safe.py'] else ''
        assert workflow(fake,b)==0
        assert calls==[['refresh_history_safe.py'],['audit_paper_results.py','--batch',bid],['-c',COLLECT],['paper_predictions.py','--record'],['grade_paper_results.py','--batch',bid],['paper_dashboard.py']]
        assert not any('--apply' in a or '--apply-plan' in a or '--approvals' in a for a in calls)
        manifest['new_rows']=[{}]; write(); calls.clear()
        assert workflow(fake,b)==2 and calls==[['refresh_history_safe.py']]
        manifest['new_rows']=[]; manifest['new_canonical_names']=['Unknown']; write(); calls.clear()
        assert workflow(fake,b)==2 and len(calls)==1
        manifest['new_canonical_names']=[]; write(); calls.clear()
        def fail(label,args):
            r=fake(label,args)
            if args[0]=='-c': raise Stop('simulated collection failure')
            return r
        try: workflow(fail,b)
        except Stop: pass
        else: raise AssertionError('Expected collection failure')
        assert len(calls)==3
        manifest['archive_sha256']='invalid'; write(); calls.clear()
        try: workflow(fake,b)
        except Stop: pass
        else: raise AssertionError('Invalid archive accepted')
        assert len(calls)==1
        p=b/'lock'
        with lock(p):
            try:
                with lock(p): pass
            except Stop: pass
            else: raise AssertionError('Concurrent run accepted')
        assert not p.exists()
    print('Synthetic workflow tests passed: fixed command order, review stops, fail-fast, archive hash, exclusive lock, no auto-apply or approvals.')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(); g.add_argument('--self-test',action='store_true'); g.add_argument('--run',action='store_true')
    a=p.parse_args()
    if hasattr(sys.stdout,'reconfigure'): sys.stdout.reconfigure(errors='replace')
    if a.self_test: self_test(); return 0
    if not a.run:
        print('OFFLINE PLAN ONLY — no network, database access or writes.')
        print('History preview -> stop for new rows/unfamiliar names -> archive audit -> fixture collection -> paper recording -> grading preview -> dashboard summary.')
        print('Use --run explicitly to execute. No automatic history import, grades, bookings or Telegram.')
        return 0
    preflight()
    with lock(ROOT/'data'/'daily_paper_workflow.lock'):
        return workflow(run_child,BATCHES)

if __name__=='__main__':
    try: sys.exit(main())
    except (Exception, KeyboardInterrupt) as e:
        print('STOPPED:',str(e) or type(e).__name__,file=sys.stderr)
        sys.exit(1)
