"""Import staged football-data.co.uk history, with an audit-only default.

Place beside update_history.py in the project root. No network calls.
Run without arguments for a preview; --apply makes an atomic database update.
Existing event IDs and records are preserved, including legacy season labels.
"""
import argparse
import csv
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from update_history import SEASONS, REQUIRED, parse_date

ROOT = Path(__file__).resolve().parent
LABELS = {'2526': '2025-26', '2627': '2026-27'}
SOURCE = 'football-data.co.uk'


def plan(con, staging, divisions, resolve, today):
    existing = defaultdict(set)
    ids = set()
    for eid, comp, home, away, day, hg, ag in con.execute(
        'SELECT event_id, competition, home_team, away_team, '
        'substr(kickoff_utc,1,10), home_goals, away_goals FROM team_matches'
    ):
        existing[(comp, home, away, day)].add((hg, ag))
        ids.add(eid)
    seen = set()
    pending = []
    totals = Counter()
    for season, (start, end) in SEASONS.items():
        for division, comp in divisions.items():
            path = staging / season / (division + '.csv')
            stats = Counter()
            with path.open(encoding='utf-8-sig', newline='') as f:
                reader = csv.DictReader(f)
                if not REQUIRED.issubset(reader.fieldnames or []):
                    raise ValueError(f'{path}: required columns missing')
                for line, row in enumerate(reader, 2):
                    h = (row.get('HomeTeam') or '').strip()
                    a = (row.get('AwayTeam') or '').strip()
                    day = parse_date(row.get('Date') or '')
                    try:
                        score = (int(row['FTHG']), int(row['FTAG']))
                    except (ValueError, TypeError, KeyError):
                        stats['skipped'] += 1
                        continue
                    if not h or not a or day is None or min(score) < 0:
                        stats['skipped'] += 1
                        continue
                    if not start <= day <= min(end, today) or (row.get('Div') or division).strip() != division:
                        raise ValueError(f'{path}:{line}: out-of-scope completed match')
                    home, away = resolve(h), resolve(a)
                    if not home or not away or home == away:
                        raise ValueError(f'{path}:{line}: invalid canonical teams')
                    key = (comp, home, away, day.isoformat())
                    if key in seen:
                        raise ValueError(f'{path}:{line}: duplicate staged match {key!r}')
                    seen.add(key)
                    if key in existing:
                        if existing[key] != {score}:
                            raise ValueError(f'{path}:{line}: conflicting historical scores {key!r}')
                        stats['overlap'] += 1
                        continue
                    kickoff = datetime.combine(day, datetime.min.time()).isoformat()
                    eid = f'fdcouk_{LABELS[season]}_{division}_{h}_{a}_{kickoff}'
                    if eid in ids:
                        raise ValueError(f'{path}:{line}: event ID collision {eid!r}')
                    ids.add(eid)
                    pending.append((eid, comp, home, away, *score, kickoff, SOURCE))
                    stats['new'] += 1
            if stats['new'] + stats['overlap'] == 0:
                raise ValueError(f'{path}: no valid completed matches')
            totals.update(stats)
            totals['files'] += 1
            print(f'{season} {division:4} new={stats["new"]:4} overlap={stats["overlap"]:4} skipped={stats["skipped"]}')
    return pending, totals


def backup(db):
    path = db.parent / ('real_football_pre_history_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '.db')
    # Reserve a unique file; never overwrite a previous backup.
    with path.open('xb'):
        pass
    src = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=30)
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
        if dst.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('Backup integrity check failed')
    finally:
        dst.close()
        src.close()
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Commit audited new records after making a backup')
    args = parser.parse_args()
    from src.history_csv import DIVISION_NAMES
    from src.team_aliases import resolve_fdcouk_team
    db = ROOT / 'data' / 'real_football.db'
    if not db.is_file():
        raise FileNotFoundError(db)
    mode = 'rw' if args.apply else 'ro'
    con = sqlite3.connect(db.as_uri() + '?mode=' + mode, uri=True, timeout=30)
    try:
        # Reserve the writer slot before auditing so another writer cannot
        # change the audited data between validation, backup and commit.
        con.execute('BEGIN IMMEDIATE' if args.apply else 'BEGIN')
        before = con.execute('SELECT COUNT(*) FROM team_matches').fetchone()[0]
        pending, stats = plan(con, ROOT / 'data' / 'csv_staging', DIVISION_NAMES, resolve_fdcouk_team, date.today())
        print('\nTOTALS:', dict(stats))
        print(f'Before: {before} | New: {len(pending)} | Expected after: {before + len(pending)}')
        if not args.apply:
            print('PREVIEW ONLY: database unchanged.')
            return
        if not pending:
            print('Nothing to import. Database unchanged.')
            return
        if con.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('Original database integrity check failed')
        print('Verified backup:', backup(db))
        con.executemany('''INSERT INTO team_matches
            (event_id, competition, home_team, away_team, home_goals, away_goals, kickoff_utc, source)
            VALUES (?,?,?,?,?,?,?,?)''', pending)
        after = con.execute('SELECT COUNT(*) FROM team_matches').fetchone()[0]
        if after != before + len(pending):
            raise RuntimeError('Unexpected historical row count; rolling back')
        if con.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('Post-import integrity check failed; rolling back')
        con.commit()
        print(f'COMMITTED: {len(pending)} new matches; {after} total historical records.')
    finally:
        # Rolls back on any exception or on the read-only preview path.
        if con.in_transaction:
            con.rollback()
        con.close()


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        raise SystemExit(f'STOPPED: {exc}')
