"""Manually reviewed paper-result grading. No network or booking.
Default is read-only. A matching archive/database row is NOT independent evidence.
Approvals must be supplied by a human who checked an official final result.
"""
import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

sys.dont_write_bytecode = True
import audit_paper_results as audit
import paper_predictions as paper
import paper_dashboard as dashboard
import refresh_history_safe as refresh

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'real_football.db'
FIELDS = ('event_id','model_version','competition_key','canonical_home','canonical_away','kickoff_utc','result_event_id','home_goals','away_goals','result_source','division','csv_line','csv_sha256','raw_home','raw_away')
REVIEW = ('official_url','reviewed_at_utc','reviewer','confirmed_final_and_identity','evidence_file','evidence_sha256')
SCHEMA = '''CREATE TABLE IF NOT EXISTS paper_grade_evidence(
 event_id TEXT NOT NULL, model_version TEXT NOT NULL, batch_id TEXT NOT NULL,
 archive_sha256 TEXT NOT NULL, approval_json TEXT NOT NULL, graded_at_utc TEXT NOT NULL,
 PRIMARY KEY(event_id,model_version))'''

def canonical_json(x):
    return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':'))

def outcomes(h,a):
    return dict(over15=h+a>=2,home_win=h>a,draw=h==a,away_win=h<a,double_1x=h>=a,double_x2=h<=a)

def candidate_dicts(candidates):
    return [dict(zip(FIELDS,c,strict=True)) for c in candidates]

def checked_approval(a, candidate, now, folder):
    if not isinstance(a,dict) or set(a)!=set(FIELDS+REVIEW):
        raise ValueError('Approval requires all candidate and review fields exactly')
    if any(a[k]!=candidate[k] for k in FIELDS):
        raise ValueError('Approval differs from current candidate')
    if type(a['home_goals']) is not int or type(a['away_goals']) is not int:
        raise ValueError('Invalid approved score')
    if a['confirmed_final_and_identity'] is not True:
        raise ValueError('Explicit human confirmation required')
    if not isinstance(a['reviewer'],str) or not a['reviewer'].strip():
        raise ValueError('Reviewer required')
    u=urlsplit(a['official_url'])
    if u.scheme!='https' or not u.hostname or u.username or u.password:
        raise ValueError('Official HTTPS source URL required')
    st=paper.utc(a['kickoff_utc']); reviewed=paper.utc(a['reviewed_at_utc'])
    if not st or not reviewed or not st+timedelta(hours=2)<=reviewed<=now:
        raise ValueError('Review must be after match and not in the future')
    name=a['evidence_file']
    if not isinstance(name,str) or Path(name).name!=name or '/' in name or '\\' in name or name in ('.','..'):
        raise ValueError('Evidence file must be a filename beside approvals JSON')
    path=folder/name
    if not path.is_file() or path.stat().st_size not in range(1,20_000_001):
        raise ValueError('Missing/empty/oversize evidence file')
    if sha256(path.read_bytes()).hexdigest()!=a['evidence_sha256']:
        raise ValueError('Evidence file hash mismatch')
    return a

def plan(con,candidates,approvals,now,folder,batch,digest):
    index={(c['event_id'],c['model_version']):c for c in candidate_dicts(candidates)}
    if len(index)!=len(candidates): raise ValueError('Duplicate candidate cohort')
    groups=defaultdict(list)
    for r in con.execute('SELECT '+','.join(dashboard.FIELDS)+' FROM paper_predictions'):
        d=dict(zip(dashboard.FIELDS,r)); groups[d['event_id'],d['model_version']].append(d)
    entries=[]; seen=set()
    if not isinstance(approvals,list): raise ValueError('Approvals JSON must contain an array')
    for a in approvals:
        if not isinstance(a,dict): raise ValueError('Invalid approval')
        key=(a.get('event_id'),a.get('model_version'))
        if key in seen or key not in index: raise ValueError('Duplicate approval or not a current ungraded candidate: '+str(key))
        seen.add(key)
        a=checked_approval(a,index[key],now,folder)
        rows=groups[key]
        if dashboard.validate_group(rows,now)!='Awaiting result verification':
            raise ValueError('Invalid or already graded cohort: '+str(key))
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_grade_evidence'").fetchone():
            if con.execute('SELECT 1 FROM paper_grade_evidence WHERE event_id=? AND model_version=?',key).fetchone():
                raise ValueError('Existing grade evidence')
        entries.append((a,sorted(rows,key=lambda r:r['market'])))
    entries.sort(key=lambda e:(e[0]['event_id'],e[0]['model_version']))
    h=sha256(canonical_json([batch,digest,entries]).encode()).hexdigest()
    return entries,h

def write_grades(con,entries,batch,digest,now):
    if not entries: return 0
    if not con.in_transaction: raise RuntimeError('Transaction required')
    con.execute(SCHEMA)
    count=0
    for a,rows in entries:
        key=(a['event_id'],a['model_version']); stamp=now.isoformat()
        con.execute('INSERT INTO paper_grade_evidence VALUES(?,?,?,?,?,?)',(*key,batch,digest,canonical_json(a),stamp))
        for market,won in outcomes(a['home_goals'],a['away_goals']).items():
            n=con.execute('''UPDATE paper_predictions SET result=?,graded_at_utc=?,result_event_id=?
                WHERE event_id=? AND model_version=? AND market=? AND result IS NULL
                AND graded_at_utc IS NULL AND result_event_id IS NULL''',
                ('win' if won else 'loss',stamp,a['result_event_id'],*key,market)).rowcount
            if n!=1: raise RuntimeError('Grade row changed; rollback required')
            count+=n
    return count

def self_test():
    now=datetime(2026,12,14,12,tzinfo=timezone.utc)
    with TemporaryDirectory() as d, closing(sqlite3.connect(':memory:')) as con:
        folder=Path(d); proof=folder/'test.txt'; proof.write_text('Synthetic evidence only')
        con.execute(paper.SCHEMA)
        for m,_,sel,_ in paper.MARKETS:
            vals=dict.fromkeys(paper.COLS,'test')
            vals.update(event_id='e',model_version='hybrid_v2',market=m,selection=sel,predicted_prob={'home_win':.4,'draw':.3,'away_win':.3}.get(m,.7),market_probability=None,odds=None,odds_captured_at=None,competition_key='Test',canonical_home='A',canonical_away='B',kickoff_utc='2026-12-12T12:00:00+00:00',predicted_at_utc='2026-12-11T12:00:00+00:00',history_cutoff='2026-12-11')
            con.execute('INSERT INTO paper_predictions('+','.join(paper.COLS)+') VALUES('+','.join('?' for _ in paper.COLS)+')',tuple(vals[k] for k in paper.COLS))
        con.commit()
        cand=('e','hybrid_v2','Test','A','B','2026-12-12T12:00:00+00:00','csv-e',2,1,'football-data.co.uk','T',2,'hash','A','B')
        a=dict(zip(FIELDS,cand)); a.update(official_url='https://example.com/test',reviewed_at_utc='2026-12-13T12:00:00+00:00',reviewer='synthetic',confirmed_final_and_identity=True,evidence_file=proof.name,evidence_sha256=sha256(proof.read_bytes()).hexdigest())
        def p(approvals): return plan(con,[cand],approvals,now,folder,'batch','digest')
        assert p([])[0]==[]
        for bad in ([dict(a,home_goals=3)],[dict(a,confirmed_final_and_identity=False)],[dict(a,evidence_sha256='bad')],[dict(a,reviewed_at_utc='2026-12-12T12:01:00+00:00')],[a,a]):
            try: p(bad)
            except ValueError: pass
            else: raise AssertionError('Invalid approval accepted')
        entries,h=p([a]); assert h==p([a])[1]
        before=con.execute('SELECT '+','.join(paper.COLS)+' FROM paper_predictions').fetchall()
        con.execute('BEGIN'); assert write_grades(con,entries,'batch','digest',now)==6; con.rollback()
        assert con.execute('SELECT COUNT(*) FROM paper_predictions WHERE result IS NOT NULL').fetchone()[0]==0
        con.execute('BEGIN'); assert write_grades(con,entries,'batch','digest',now)==6; con.commit()
        assert con.execute('SELECT '+','.join(paper.COLS)+' FROM paper_predictions').fetchall()==before
        assert dict(con.execute('SELECT market,result FROM paper_predictions'))=={k:'win' if v else 'loss' for k,v in outcomes(2,1).items()}
        assert con.execute('SELECT COUNT(*) FROM paper_grade_evidence').fetchone()[0]==1
        try: p([a])
        except ValueError: pass
        else: raise AssertionError('Regrade accepted')
        assert sum(outcomes(0,0)[k] for k in ('home_win','draw','away_win'))==1
    print('Grading tests passed: approval binding, evidence hash, time guard, duplicate rejection, six outcomes, rollback, immutable prediction fields, regrade rejection.')

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--self-test',action='store_true'); p.add_argument('--batch'); p.add_argument('--approvals',type=Path); p.add_argument('--apply-plan'); args=p.parse_args()
    self_test()
    if args.self_test: return
    if not args.batch or not args.batch.isascii() or not args.batch.replace('_','').isalnum(): raise ValueError('Valid --batch required')
    if args.apply_plan and not args.approvals: raise ValueError('Apply requires approvals file')
    from src.history_csv import DIVISION_NAMES
    from src.team_aliases import resolve_fdcouk_team
    from src.fixture_identity import canonical_history_team
    now=datetime.now(timezone.utc)
    archive,downloaded,_,digest=audit.load_batch(refresh.BATCHES/args.batch,DIVISION_NAMES,resolve_fdcouk_team,canonical_history_team,now)
    approvals=json.loads(args.approvals.read_text(encoding='utf-8')) if args.approvals else []
    folder=args.approvals.resolve().parent if args.approvals else ROOT
    mode='rw' if args.apply_plan else 'ro'
    with closing(sqlite3.connect(DB.resolve().as_uri()+'?mode='+mode,uri=True,timeout=15)) as con:
        con.execute('BEGIN IMMEDIATE' if args.apply_plan else 'BEGIN')
        counts,obs,candidates=audit.candidate_audit(con,archive,canonical_history_team,now,downloaded)
        print('Batch:',args.batch,'| archive rows:',len(archive)); print('Cohorts:',dict(counts)); print('Observations:',dict(obs)); print('Manual review candidates:',len(candidates))
        for c in candidate_dicts(candidates): print('REVIEW:',canonical_json(c))
        entries,h=plan(con,candidates,approvals,now,folder,args.batch,digest)
        print('Approved cohorts:',len(entries),'| observations:',6*len(entries)); print('Plan SHA256:',h)
        if not args.apply_plan:
            print('PREVIEW ONLY: no grades or database changes. Human official-source verification required.'); return
        if h!=args.apply_plan: raise ValueError('Plan changed; run fresh preview')
        if not entries: print('Nothing to grade; no database changes.'); return
        backup=DB.with_name('real_football_pre_grade_'+now.strftime('%Y%m%d_%H%M%S_%f')+'.db')
        with closing(sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True)) as source, closing(sqlite3.connect(backup)) as dest:
            source.backup(dest)
            if dest.execute('PRAGMA integrity_check').fetchone()!=('ok',): raise RuntimeError('Backup integrity failed')
        print('Backup:',backup)
        try:
            n=write_grades(con,entries,args.batch,digest,now); con.commit()
        except BaseException:
            con.rollback(); raise
        print('RECORDED GRADES:',n,'| manual review evidence preserved; no booking/network.')

if __name__=='__main__':
    try: main()
    except Exception as e: raise SystemExit('STOPPED: '+str(e))
