"""Read-only archive-backed result candidate audit for paper predictions.
No network, booking, or grading. Date-only CSV matching is evidence for review,
not proof of event identity or official final status.
"""
import argparse
import csv
import io
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

sys.dont_write_bytecode = True
import refresh_history_safe as refresh
import paper_predictions as paper

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'real_football.db'
MARKETS = {m[0]: m[2] for m in paper.MARKETS}


def archive_index(files, divisions, resolve, canonical, cutoff):
    """Index only valid completed prior-date rows, preserving source evidence."""
    index = {}
    season, _, start, end = refresh.season_for(cutoff)
    if set(files) != set(divisions):
        raise ValueError('Incomplete archive')
    for div, comp in divisions.items():
        data = files[div]
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = data.decode('cp1252')
        reader = csv.DictReader(io.StringIO(text, newline=''))
        if not refresh.REQUIRED.issubset(reader.fieldnames or []):
            raise ValueError(f'{div}: missing columns')
        for line, r in enumerate(reader, 2):
            hg, ag, ftr = ((r.get(k) or '').strip() for k in ('FTHG','FTAG','FTR'))
            if not hg and not ag and not ftr:
                continue
            h, a = ((r.get(k) or '').strip() for k in ('HomeTeam','AwayTeam'))
            day = refresh.parse_day(r.get('Date'))
            if not h or not a or (r.get('Div') or '').strip() != div or not start <= day < end:
                raise ValueError(f'{div}:{line}: invalid identity/date')
            if not all(s.isascii() and s.isdecimal() for s in (hg,ag)):
                raise ValueError(f'{div}:{line}: invalid score')
            hg, ag = int(hg), int(ag)
            if ftr != ('H' if hg > ag else 'A' if ag > hg else 'D'):
                raise ValueError(f'{div}:{line}: FTR conflict')
            if day >= cutoff:
                continue
            ch, ca = canonical(comp, resolve(h)), canonical(comp, resolve(a))
            if not ch or not ca or ch == ca:
                raise ValueError(f'{div}:{line}: invalid canonical identity')
            key = comp, ch, ca, day.isoformat()
            if key in index:
                raise ValueError(f'Duplicate archive match: {key}')
            index[key] = (hg, ag, div, line, sha256(data).hexdigest(), h, a)
    return index


def verify_mapping_hashes(code_hashes, root):
    """Normalize manifest path separators, never relax exact byte hash checks."""
    if not isinstance(code_hashes, dict):
        raise ValueError('Invalid code_hashes manifest')
    normalized = {}
    for name, digest in code_hashes.items():
        if not isinstance(name, str) or not isinstance(digest, str):
            raise ValueError('Invalid code_hashes manifest entry')
        key = name.replace(chr(92), '/')
        if key in normalized:
            raise ValueError(f'Duplicate normalized manifest path: {key}')
        normalized[key] = digest
    for name in ('src/fixture_identity.py', 'src/team_aliases.py', 'src/history_csv.py'):
        if name not in normalized:
            raise ValueError(f'Missing mapping fingerprint: {name}; download fresh batch')
        if normalized[name] != sha256((root / name).read_bytes()).hexdigest():
            raise ValueError(f'Mapping/source changed since audit: {name}; download fresh batch')


def load_batch(folder, divisions, resolve, canonical, now):
    manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    blob = (folder / 'source.zip').read_bytes()
    digest = sha256(blob).hexdigest()
    downloaded = paper.utc(manifest['downloaded_at_utc'])
    cutoff = datetime.fromisoformat(manifest['cutoff']).date()
    if manifest['batch_id'] != folder.name or digest != manifest['archive_sha256']:
        raise ValueError('Batch ID or archive hash mismatch')
    if not downloaded or downloaded > now or cutoff != downloaded.date():
        raise ValueError('Invalid batch time/cutoff')
    season, *_ = refresh.season_for(cutoff)
    if manifest['source_url'] != f'{refresh.BASE}/{season}/data.zip':
        raise ValueError('Unexpected source URL')
    # Refuse to reinterpret archive identities with changed mapping code.
    verify_mapping_hashes(manifest['code_hashes'], ROOT)
    files = refresh.archive_files(blob, divisions)
    return archive_index(files, divisions, resolve, canonical, cutoff), downloaded, cutoff, digest


def candidate_audit(con, archive, canonical, now, downloaded):
    if not paper.exists(con):
        raise ValueError('Paper prediction table absent')
    paper.keys(con)
    history = defaultdict(list)
    byid = defaultdict(list)
    for eid,c,h,a,hg,ag,stamp,source in con.execute('SELECT event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc,source FROM team_matches'):
        day = refresh.day_of(stamp)
        if not day or not isinstance(h,str) or not isinstance(a,str):
            continue
        key = c,canonical(c,h),canonical(c,a),day.isoformat()
        record = (eid,hg,ag,stamp,source,key)
        history[key].append(record)
        if eid: byid[eid].append(record)
    groups = defaultdict(list)
    for r in con.execute('''SELECT event_id,model_version,market,selection,competition_key,
        canonical_home,canonical_away,kickoff_utc,predicted_at_utc,result FROM paper_predictions
        ORDER BY event_id,model_version,market'''):
        groups[r[:2]].append(r)
    counts = Counter(); observations = Counter(); candidates=[]
    for (eid,version), rows in groups.items():
        def mark(status):
            counts[status]+=1; observations[status]+=len(rows)
        if all(r[9] is not None for r in rows):
            mark('already graded'); continue
        if any(r[9] is not None for r in rows):
            mark('mixed grades - review'); continue
        if len(rows)!=len(MARKETS) or {r[2]:r[3] for r in rows}!=MARKETS or len({r[4:9] for r in rows})!=1:
            mark('inconsistent prediction cohort'); continue
        c,h,a,start,pred=rows[0][4:9]
        st,pt=paper.utc(start),paper.utc(pred)
        if not st or not pt or not pt<st or pt>now or not h or not a or h==a:
            mark('invalid prediction identity/time'); continue
        if st>=now:
            mark('scheduled future'); continue
        # A prior-day result is necessary, but cannot by itself verify event identity.
        if st.date()>=now.date():
            mark('same UTC day - deferred'); continue
        if downloaded<=st or downloaded.date()<=st.date():
            mark('archive predates eligible result day'); continue
        key=c,h,a,st.date().isoformat()
        # Exact ID conflicts block date matching, including different timestamps.
        exact=byid[eid]
        if exact and (len(exact)!=1 or exact[0][5]!=key or paper.utc(exact[0][3])!=st):
            mark('exact ID conflict'); continue
        entry=archive.get(key)
        if entry is None:
            mark('no archive candidate'); continue
        matches=history[key]
        if not matches:
            mark('archive candidate not imported'); continue
        if len(matches)!=1:
            mark('ambiguous database result'); continue
        rid,hg,ag,stamp,source,_=matches[0]
        if not rid or type(hg) is not int or type(ag) is not int or (hg,ag)!=entry[:2]:
            mark('archive/database score conflict'); continue
        if source!=refresh.SOURCE and not (exact and exact[0]==matches[0]):
            mark('database source requires review'); continue
        mark('archive-backed candidate - manual verification')
        candidates.append((eid,version,c,h,a,start,rid,hg,ag,source,*entry[2:]))
    return counts,observations,candidates


def fingerprint_self_test():
    from tempfile import TemporaryDirectory
    from pathlib import PureWindowsPath
    with TemporaryDirectory() as folder:
        root = Path(folder)
        (root / 'src').mkdir()
        names = ('src/fixture_identity.py', 'src/team_aliases.py', 'src/history_csv.py')
        for name in names:
            (root / name).write_bytes(name.encode('utf-8'))
        posix = {name: sha256((root / name).read_bytes()).hexdigest() for name in names}
        windows = {str(PureWindowsPath(name)): digest for name, digest in posix.items()}
        verify_mapping_hashes(posix, root)
        verify_mapping_hashes(windows, root)
        missing = dict(windows)
        del missing[str(PureWindowsPath(names[0]))]
        bad = dict(windows)
        bad[str(PureWindowsPath(names[0]))] = '0' * 64
        collision = {**windows, names[0]: posix[names[0]]}
        for hashes in (missing, bad, collision):
            try:
                verify_mapping_hashes(hashes, root)
            except ValueError:
                pass
            else:
                raise AssertionError('Invalid mapping fingerprint accepted')
        (root / names[0]).write_bytes(b'changed source')
        try:
            verify_mapping_hashes(windows, root)
        except ValueError:
            pass
        else:
            raise AssertionError('Changed source accepted')
    print('Fingerprint tests passed: Windows/POSIX paths, missing hash, wrong hash, duplicate path, changed source.')


def self_test():
    fingerprint_self_test()
    con=sqlite3.connect(':memory:')
    con.execute(paper.SCHEMA)
    con.execute('CREATE TABLE team_matches(event_id TEXT,competition TEXT,home_team TEXT,away_team TEXT,home_goals INTEGER,away_goals INTEGER,kickoff_utc TEXT,source TEXT)')
    header='Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n'
    data=(header+'T,12/12/26,A,B,2,1,H\n').encode()
    now=datetime(2026,12,14,12,tzinfo=timezone.utc)
    canon=lambda c,t:t
    archive=archive_index({'T':data},{'T':'Test'},lambda t:t,canon,now.date())
    def add(eid,start):
        for market,sel in MARKETS.items():
            row=(eid,'hybrid_v2',market,sel,.5,None,None,None,'Test','Test','cat','tour','A','B','A','B',start,'2026-12-11T12:00:00+00:00','2026-12-11','2026-12-11T12:00:00+00:00','f','m','i','a','h','test')
            con.execute('INSERT INTO paper_predictions ('+','.join(paper.COLS)+') VALUES ('+','.join('?' for _ in row)+')',row)
    add('future','2026-12-15T12:00:00+00:00')
    add('past','2026-12-12T12:00:00+00:00')
    def audit(downloaded=now): return candidate_audit(con,archive,canon,now,downloaded)
    assert audit()[0]=={'scheduled future':1,'archive candidate not imported':1}
    con.execute('INSERT INTO team_matches VALUES (?,?,?,?,?,?,?,?)',('csv','Test','A','B',2,1,'2026-12-12T00:00:00',refresh.SOURCE))
    assert len(audit()[2])==1 and audit()[1]['archive-backed candidate - manual verification']==6
    assert audit(datetime(2026,12,12,10,tzinfo=timezone.utc))[0]['archive predates eligible result day']==1
    con.execute('UPDATE team_matches SET home_goals=3')
    assert audit()[0]['archive/database score conflict']==1
    con.execute('UPDATE team_matches SET home_goals=2')
    con.execute('INSERT INTO team_matches SELECT * FROM team_matches')
    assert audit()[0]['ambiguous database result']==1
    con.execute('DELETE FROM team_matches WHERE rowid=(SELECT MAX(rowid) FROM team_matches)')
    con.execute("UPDATE team_matches SET event_id='past'")
    assert audit()[0]['exact ID conflict']==1
    assert con.execute('SELECT COUNT(*) FROM paper_predictions WHERE result IS NOT NULL').fetchone()[0]==0
    for bad in (data+data.splitlines(keepends=True)[1],data.replace(b'2,1,H',b'2,1,D')):
        try: archive_index({'T':bad},{'T':'Test'},lambda t:t,canon,now.date())
        except ValueError: pass
        else: raise AssertionError('Invalid source accepted')
    con.close()
    print('Synthetic tests passed: future fixtures, archive timing, missing imports, score conflicts, ambiguous results, exact ID conflicts, source duplicates/FTR, no grading.')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument('--self-test',action='store_true'); g.add_argument('--batch',metavar='BATCH_ID')
    args=p.parse_args(); self_test()
    if args.self_test: return
    if not args.batch.isascii() or not args.batch.replace('_','').isalnum():
        raise ValueError('Invalid batch ID')
    from src.history_csv import DIVISION_NAMES
    from src.team_aliases import resolve_fdcouk_team
    from src.fixture_identity import canonical_history_team
    now=datetime.now(timezone.utc)
    archive,downloaded,cutoff,digest=load_batch(refresh.BATCHES/args.batch,DIVISION_NAMES,resolve_fdcouk_team,canonical_history_team,now)
    con=sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True)
    try:
        con.execute('BEGIN')
        counts,obs,candidates=candidate_audit(con,archive,canonical_history_team,now,downloaded)
        print('Batch:',args.batch,'| archive SHA256:',digest,'| cutoff:',cutoff)
        print('Validated archive result rows:',len(archive))
        print('Fixture/model cohorts:',dict(counts))
        print('Prediction observations:',dict(obs))
        print('Archive-backed review candidates:',len(candidates))
        for row in candidates: print('REVIEW:',row)
        print('READ ONLY: no grades or database changes. CSV date is not verified kickoff; manual event identity and final-score verification required.')
    finally: con.close()

if __name__=='__main__':
    try: main()
    except Exception as exc: raise SystemExit(f'STOPPED: {exc}')
