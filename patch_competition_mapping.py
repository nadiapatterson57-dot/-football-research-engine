"""Preview-first competition/team identity patch. Run from project root.
Default: read-only database audit. --apply: patch source only after preview.
No downloads, booking requests, Telegram calls or database writes.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent
MODEL = ROOT / 'src' / 'model.py'
HELPER = ROOT / 'src' / 'fixture_identity.py'
DB = ROOT / 'data' / 'real_football.db'

HELPER_SOURCE = '''"""Explicit country/tournament mapping to existing historical buckets."""
import json

# Only supported domestic competition names; unknown pairs fail closed.
# Provider tournament IDs are reported by the audit, not guessed or hard-coded.
COUNTRY_LEAGUES = {
    'england': {
        'premier league': 'Premier League', 'championship': 'Championship',
        'league one': 'League One', 'league 1': 'League One',
        'league two': 'League Two', 'league 2': 'League Two',
        'national league': 'National League',
    },
    'germany': {'bundesliga': 'Bundesliga', '2. bundesliga': '2. Bundesliga'},
    'spain': {'laliga': 'Primera Division', 'la liga': 'Primera Division',
              'primera division': 'Primera Division', 'laliga 2': 'Segunda Division',
              'la liga 2': 'Segunda Division', 'segunda division': 'Segunda Division'},
    'italy': {'serie a': 'Serie A', 'serie b': 'Serie B'},
    'france': {'ligue 1': 'Ligue 1', 'ligue 2': 'Ligue 2'},
    'netherlands': {'eredivisie': 'Eredivisie'},
    'portugal': {'liga portugal': 'Primeira Liga', 'primeira liga': 'Primeira Liga'},
    'belgium': {'pro league': 'Jupiler Pro League', 'jupiler pro league': 'Jupiler Pro League'},
    'turkey': {'super lig': 'Super Lig', 'süper lig': 'Super Lig'},
    'greece': {'super league': 'Super League'},
    'scotland': {'premiership': 'Premiership'},
    'brazil': {'brasileiro serie a': 'Campeonato Brasileiro Série A',
               'brasileiro série a': 'Campeonato Brasileiro Série A',
               'campeonato brasileiro série a': 'Campeonato Brasileiro Série A'},
}
COUNTRY_ALIASES = {'türkiye': 'turkey', 'turkiye': 'turkey', 'the netherlands': 'netherlands'}

# Exact, competition-scoped names observed in the user's database and fixtures.
TEAM_EQUIVALENTS = {
    'Bundesliga': {'SV 07 Elversberg': 'Elversberg', 'Hamburger SV': 'Hamburg',
                   'Schalke': 'Schalke 04'},
    'Championship': {'Wrexham AFC': 'Wrexham', 'Middlesbrough': 'Middlesbrough FC',
                     'Millwall': 'Millwall FC', 'Plymouth': 'Plymouth Argyle FC'},
    'Eredivisie': {'SC Telstar': 'Telstar', 'Willem II Tilburg': 'Willem II',
                   'ADO Den Haag': 'Den Haag', 'SC Cambuur': 'Cambuur',
                   'FC Groningen': 'Groningen', 'AZ': 'AZ Alkmaar',
                   "FC Twente '65": 'FC Twente', 'For Sittard': 'Fortuna Sittard',
                   'NEC': 'NEC Nijmegen', 'PSV': 'PSV Eindhoven',
                   'SBV Excelsior': 'Excelsior Rotterdam', 'Zwolle': 'PEC Zwolle'},
}


def fixture_identity(raw):
    """Return category name/id and tournament name/id; fail closed if absent."""
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        sport = data['sport']
        if sport.get('id') != 'sr:sport:1' and sport.get('name') != 'Football':
            return ('', '', '', '')
        category = sport['category']
        tournament = category['tournament']
        return tuple(str(x or '').strip() for x in (
            category.get('name'), category.get('id'), tournament.get('name'), tournament.get('id')))
    except (ValueError, TypeError, KeyError, AttributeError):
        return ('', '', '', '')


def fixture_history_competition(raw):
    country, category_id, tournament, tournament_id = fixture_identity(raw)
    if not country or not category_id or not tournament or not tournament_id:
        return None
    c = country.casefold()
    c = COUNTRY_ALIASES.get(c, c)
    return COUNTRY_LEAGUES.get(c, {}).get(tournament.casefold())


def canonical_history_team(competition, name):
    return TEAM_EQUIVALENTS.get(competition, {}).get(name, name)
'''

# Exact anchors based on the supplied model.py. Refuse unexpected versions.
REPLACEMENTS = [
    ('from .team_aliases import resolve_team, resolve_competition',
     'from .team_aliases import resolve_team, resolve_competition\nfrom .fixture_identity import fixture_history_competition, canonical_history_team'),
    ('        h, a, hg, ag = r[0], r[1], r[2], r[3]\n',
     '        h, a, hg, ag = r[0], r[1], r[2], r[3]\n        h = canonical_history_team(fd_competition, h)\n        a = canonical_history_team(fd_competition, a)\n'),
    ('SELECT event_id, competition, home_team, away_team\n            FROM fixtures',
     'SELECT event_id, competition, home_team, away_team, raw_json\n            FROM fixtures'),
    ('            fd_comp = resolve_competition(comp)\n            home_fd = resolve_team(home)\n            away_fd = resolve_team(away)',
     '''            fd_comp = fixture_history_competition(f[4])
            if fd_comp is None:
                results.append({
                    "event_id": event_id, "home": home, "away": away,
                    "competition": comp, "status": "no history",
                    "probabilities": None,
                    "reason": "unsupported or unidentified country/tournament",
                })
                continue
            home_fd = canonical_history_team(fd_comp, resolve_team(home))
            away_fd = canonical_history_team(fd_comp, resolve_team(away))'''),
]


def patched_model(source):
    for old, new in REPLACEMENTS:
        if source.count(old) != 1:
            raise RuntimeError('Model source differs from inspected version; no changes made. Anchor: ' + old.splitlines()[0])
        source = source.replace(old, new, 1)
    compile(source, str(MODEL), 'exec')
    compile(HELPER_SOURCE, str(HELPER), 'exec')
    return source


def audit():
    # Load proposed helper in memory so preview creates no source files.
    ns = {}
    exec(compile(HELPER_SOURCE, '<proposed helper>', 'exec'), ns)
    identity = ns['fixture_identity']
    competition_for = ns['fixture_history_competition']
    canonical = ns['canonical_history_team']
    from src.team_aliases import resolve_team, resolve_competition
    from src.model import MIN_HISTORY_MATCHES
    old_counts = defaultdict(Counter)
    new_counts = defaultdict(Counter)
    totals = Counter()
    duplicate_keys = set()
    seen = set()
    groups = defaultdict(Counter)
    missing = Counter()
    baseline = proposed = supported = total = 0
    with sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True) as con:
        for comp, h, a, hg, ag, date in con.execute('SELECT competition, home_team, away_team, home_goals, away_goals, kickoff_utc FROM team_matches'):
            if hg is None or ag is None:
                continue
            old_counts[comp].update((h, a))
            ch, ca = canonical(comp, h), canonical(comp, a)
            new_counts[comp].update((ch, ca))
            totals[comp] += hg + ag
            key = (comp, ch, ca, str(date)[:10])
            if key in seen:
                duplicate_keys.add(key)
            seen.add(key)
        for comp, h, a, raw in con.execute("SELECT competition, home_team, away_team, raw_json FROM fixtures WHERE status='not start'"):
            total += 1
            oldcomp = resolve_competition(comp)
            oh, oa = resolve_team(h), resolve_team(a)
            old_ok = bool(totals[oldcomp] > 0 and min(old_counts[oldcomp][oh], old_counts[oldcomp][oa]) >= MIN_HISTORY_MATCHES)
            baseline += old_ok
            newcomp = competition_for(raw)
            group = (*identity(raw), newcomp or 'UNSUPPORTED')
            g = groups[group]
            g['fixtures'] += 1
            g['old'] += old_ok
            if not newcomp:
                continue
            supported += 1
            nh, na = canonical(newcomp, oh), canonical(newcomp, oa)
            ok = bool(totals[newcomp] > 0 and min(new_counts[newcomp][nh], new_counts[newcomp][na]) >= MIN_HISTORY_MATCHES)
            proposed += ok
            g['new'] += ok
            if not ok:
                for original, mapped in ((h, nh), (a, na)):
                    count = new_counts[newcomp][mapped]
                    if count < MIN_HISTORY_MATCHES:
                        missing[(newcomp, original, mapped, count)] += 1
    print('COUNTRY | CATEGORY ID | TOURNAMENT | TOURNAMENT ID | HISTORY BUCKET | FIXTURES / OLD / PROPOSED')
    for group, c in sorted(groups.items()):
        print(' | '.join(group), '|', c['fixtures'], '/', c['old'], '/', c['new'])
    print('\nTOTAL:', total, '| Old eligible:', baseline, '| Supported:', supported, '| Proposed eligible:', proposed)
    print('Unsupported/unidentified:', total-supported)
    print('Canonical duplicate match groups:', len(duplicate_keys))
    for k in sorted(duplicate_keys)[:10]:
        print('  DUPLICATE:', k)
    print('\nRemaining supported team gaps (competition, fixture name, lookup name, count):')
    for k, n in missing.most_common(40):
        print(k, 'fixtures=', n)
    return len(duplicate_keys)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Back up model.py and install the source patch')
    args = parser.parse_args()
    if not MODEL.is_file() or not DB.is_file():
        raise SystemExit('Place this script in the project root beside src and data.')
    if HELPER.exists():
        raise SystemExit('fixture_identity.py already exists. Refusing to overwrite it.')
    source = MODEL.read_text(encoding='utf-8-sig')
    candidate = patched_model(source)
    duplicates = audit()
    if not args.apply:
        print('\nPREVIEW ONLY: no database or source changes.')
        return
    if duplicates:
        raise SystemExit('Canonical duplicate groups detected. Apply blocked until reviewed.')
    backup = MODEL.with_name('model.py.bak_identity_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    shutil.copy2(MODEL, backup)
    try:
        with HELPER.open('x', encoding='utf-8') as f:
            f.write(HELPER_SOURCE)
        temp = MODEL.with_name('model.py.identity_tmp')
        with temp.open('x', encoding='utf-8') as f:
            f.write(candidate)
        temp.replace(MODEL)
    except Exception:
        # If the model has not been replaced it still contains original code.
        # Only remove the newly created helper if it is exactly ours.
        if HELPER.exists() and HELPER.read_text(encoding='utf-8') == HELPER_SOURCE:
            HELPER.unlink()
        raise
    print('\nAPPLIED: model.py + fixture_identity.py. Backup:', backup)
    print('Database unchanged. No booking or Telegram requests made.')


if __name__ == '__main__':
    main()
