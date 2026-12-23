"""Preview-first, competition-scoped team identity extension.
Run in the project root. No network requests or database writes.
--apply backs up and atomically updates src/fixture_identity.py only.
"""
import argparse
import ast
from collections import Counter, defaultdict
from datetime import datetime
import os
from pathlib import Path
import pprint
import shutil
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
HELPER = ROOT / 'src' / 'fixture_identity.py'
DB = ROOT / 'data' / 'real_football.db'
sys.dont_write_bytecode = True

# Exact names from the fixture output and team_names_audit.txt. No fuzzy matching.
# Each target must actually exist in the appropriate historical bucket.
FIXTURE_ALIASES = {
    '2. Bundesliga': {
        '1 FC Nuremberg': 'Nurnberg', 'VfL 1899 Osnabruck': 'Osnabruck',
        'Energie Cottbus': 'Cottbus', 'FC St. Pauli': 'FC St. Pauli 1910',
        'Karlsruher SC': 'Karlsruhe', 'Dynamo Dresden': 'Dresden',
        'Arminia Bielefeld': 'Bielefeld', '1. FC Magdeburg': 'Magdeburg',
        'Hannover 96': 'Hannover', '1 FC Kaiserslautern': 'Kaiserslautern',
        'Eintracht Braunschweig': 'Braunschweig',
    },
    'Primera Division': {
        'Espanyol': 'RCD Espanyol de Barcelona', 'Racing Santander': 'Santander',
        'Real Sociedad': 'Real Sociedad de Fútbol', 'Malaga CF': 'Malaga',
        'Atletico Madrid': 'Club Atlético de Madrid', 'Elche CF': 'Elche',
        'RC Deportivo de A Coruna': 'La Coruna',
    },
    'Segunda Division': {
        'FC Andorra': 'Andorra', 'Club Deportivo Eldense': 'Eldense',
        'CE Sabadell FC': 'Sabadell', 'AD Ceuta': 'Ceuta', 'Burgos CF': 'Burgos',
        'Real Sociedad San Sebastian B': 'Sociedad B', 'Cordoba CF': 'Cordoba',
        'Albacete Balompie': 'Albacete', 'Tenerife CD': 'Tenerife',
        'Real Oviedo': 'Oviedo', 'Sporting Gijon': 'Sp Gijon', 'CD Castellon': 'Castellon',
    },
    'League One': {
        'Milton Keynes Dons': 'Milton Keynes Dons', 'Oxford United': 'Oxford',
        'Peterborough United': 'Peterboro', 'Cambridge United': 'Cambridge',
        'Sheffield Wednesday': 'Sheffield Wednesday FC', 'Burton Albion': 'Burton',
        'Bradford City FC': 'Bradford', 'Leicester': 'Leicester City FC',
        'Bristol Rovers': 'Bristol Rvs',
    },
    'League Two': {
        'Bristol Rovers': 'Bristol Rvs', 'Milton Keynes Dons': 'Milton Keynes Dons',
        'Bradford City FC': 'Bradford', 'Cambridge United': 'Cambridge',
    },
    'National League': {
        'Barrow AFC': 'Barrow', 'Forest Green Rovers': 'Forest Green',
        'AFC Fylde': 'Fylde', 'Southend United': 'Southend', 'AFC Hornchurch': 'Hornchurch',
        'Harrogate Town': 'Harrogate', 'Boston United FC': 'Boston Utd',
        'Yeovil Town': 'Yeovil', 'Sutton United': 'Sutton',
        'Kidderminster Harriers FC': 'Kidderminster', 'Woking FC': 'Woking',
        'Eastleigh FC': 'Eastleigh', 'Altrincham FC': 'Altrincham',
        'Boreham Wood FC': 'Boreham Wood', 'Scunthorpe United': 'Scunthorpe',
        'Worthing FC': 'Worthing', 'Gateshead FC': 'Gateshead',
        'Tamworth FC': 'Tamworth', 'Hartlepool United': 'Hartlepool',
        'FC Halifax Town': 'Halifax', 'Solihull Moors FC': 'Solihull',
        'Wealdstone FC': 'Wealdstone', 'Carlisle United': 'Carlisle',
        'Aldershot Town FC': 'Aldershot',
    },
    'Serie B': {
        'Hellas Verona': 'Hellas Verona FC', 'US Cremonese': 'Cremonese',
        'Benevento Calcio': 'Benevento', 'SC Pisa': 'Pisa', 'Calcio Padova': 'Padova',
        'Cesena FC': 'Cesena', 'Carrarese Calcio': 'Carrarese', 'US Avellino': 'Avellino',
        'Mantova 1911': 'Mantova', 'L.R. Vicenza': 'Vicenza',
        'FC Sudtirol Bolzano': 'Sudtirol', 'Sampdoria Genoa': 'Sampdoria',
        'Ascoli Calcio 1898': 'Ascoli', 'Modena FC': 'Modena',
        'US Catanzaro': 'Catanzaro', 'SS Arezzo': 'Arezzo', 'Palermo FC': 'Palermo',
    },
    'Jupiler Pro League': {
        'Royal Antwerp FC': 'Antwerp', 'KV Waasland-Beveren': 'Beveren',
        'Yellow-Red KV Mechelen': 'Mechelen', 'SV Zulte Waregem': 'Waregem',
        'Royal Charleroi SC': 'Charleroi', 'Standard Liege': 'Standard',
        'RSC Anderlecht': 'Anderlecht', 'St. Truidense VV': 'St Truiden',
        'KV Kortrijk': 'Kortrijk', 'Union Gilloise': 'St. Gilloise',
        'KVC Westerlo': 'Westerlo',
    },
    'Primeira Liga': {
        'Braga': 'Sp Braga', 'Alverca Futebol': 'Alverca',
        'Gil Vicente Barcelos': 'Gil Vicente FC', 'Casa Pia Lisbon': 'Casa Pia AC',
        'Nacional da Madeira': 'Nacional', 'Estrela Amadora': 'CF Estrela da Amadora',
        'Maritimo Madeira': 'Maritimo', 'Santa Clara Azores': 'CD Santa Clara',
        'Vitoria SC Guimaraes': 'Guimaraes',
    },
    'Super League': {
        'AE Kifisia FC': 'Kifisia', 'Atromitos Athinon': 'Atromitos', 'AEK Athens': 'AEK',
        'Volos NPS': 'Volos NFC', 'APO Levadiakos FC': 'Levadeiakos',
        'Olympiacos': 'Olympiakos', 'Panaitolikos Agrinio': 'Panetolikos',
        'POT Iraklis': 'Iraklis', 'PAE PS Kalamata': 'Kalamata', 'Aris Thessaloniki': 'Aris',
    },
    'Super Lig': {
        'Gaziantep FK': 'Gaziantep', 'Besiktas Istanbul': 'Besiktas',
        'Amed Sportif Faaliyetler': 'Amedspor', 'Goztepe Izmir': 'Goztep',
        'Kasimpasa Istanbul': 'Kasimpasa', 'Fenerbahce Istanbul': 'Fenerbahce',
        'Istanbul BB': 'Buyuksehyr', 'Erzurumspor FK': 'Erzurumspor',
        'Galatasaray Istanbul': 'Galatasaray', 'Genclerbirligi SK': 'Genclerbirligi',
        'Corum FK': 'Corum', 'Caykur Rizespor': 'Rizespor',
    },
    'Premiership': {
        'Kilmarnock FC': 'Kilmarnock', 'Hibernian FC': 'Hibernian',
        'St. Johnstone FC': 'St Johnstone', 'Motherwell FC': 'Motherwell',
        'Dundee FC': 'Dundee', 'St Mirren FC': 'St Mirren', 'Falkirk FC': 'Falkirk',
        'Heart of Midlothian FC': 'Hearts',
    },
    'Ligue 2': {'Sochaux-Montbeliard': 'Sochaux'},
    'Championship': {'Oxford United': 'Oxford'},
}
# Existing historical variants to consolidate, not new teams.
HISTORY_VARIANTS = {
    'Primeira Liga': {'Sporting Clube de Braga': 'Sp Braga', 'Sport Lisboa e Benfica': 'SL Benfica',
                     'Sporting Clube de Portugal': 'Sp Lisbon', 'Vitória SC': 'Guimaraes',
                     'GD Estoril Praia': 'Estoril Praia'},
    'Ligue 1': {'Lille OSC': 'LOSC Lille', 'Racing Club de Lens': 'RC Lens'},
}


def build_candidate(source, names, resolve):
    tree = ast.parse(source)
    matches = [n for n in tree.body if isinstance(n, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id == 'TEAM_EQUIVALENTS' for t in n.targets)]
    if len(matches) != 1:
        raise ValueError('Expected exactly one TEAM_EQUIVALENTS assignment. No changes made.')
    node = matches[0]
    old = ast.literal_eval(node.value)
    if not isinstance(old, dict):
        raise ValueError('Unexpected team mapping structure.')
    new = {c: dict(m) for c, m in old.items()}
    added = []
    absent = []
    def add(comp, alias, target):
        if target not in names[comp]:
            absent.append((comp, alias, target)); return
        m = new.setdefault(comp, {})
        if alias == target:
            return
        if alias in m:
            if m[alias] != target:
                raise ValueError(f'Conflicting mapping: {comp}: {alias!r}: {m[alias]!r} vs {target!r}')
            return
        m[alias] = target
        added.append((comp, alias, target))
    for comp, pairs in FIXTURE_ALIASES.items():
        for alias, target in pairs.items():
            add(comp, alias, target)
            add(comp, resolve(alias), target)
    for comp, pairs in HISTORY_VARIANTS.items():
        for alias, target in pairs.items():
            if alias in names[comp]:
                add(comp, alias, target)
    if absent:
        raise ValueError('Targets missing from local database: ' + repr(absent))
    # The existing helper resolves exactly one hop. Disallow chains and cycles.
    for comp, pairs in new.items():
        for alias, target in pairs.items():
            if target in pairs and pairs[target] != target:
                raise ValueError(f'Chained alias in {comp}: {alias!r} -> {target!r}')
    lines = source.splitlines(keepends=True)
    replacement = 'TEAM_EQUIVALENTS = ' + pprint.pformat(new, width=110, sort_dicts=True) + '\n'
    candidate = ''.join(lines[:node.lineno-1]) + replacement + ''.join(lines[node.end_lineno:])
    compile(candidate, str(HELPER), 'exec')
    return candidate, added


def namespace(source):
    ns = {}
    exec(compile(source, str(HELPER), 'exec'), ns)
    return ns


def audit(history, fixtures, ns, resolve, minimum):
    canon = ns['canonical_history_team']
    counts = defaultdict(Counter)
    goals = Counter()
    seen = set(); duplicates = set(); self_matches = set()
    for comp, h, a, hg, ag, date in history:
        if hg is None or ag is None:
            continue
        h, a = canon(comp, h), canon(comp, a)
        counts[comp].update((h, a))
        goals[comp] += hg + ag
        key = (comp, h, a, str(date)[:10])
        if key in seen: duplicates.add(key)
        seen.add(key)
        if h == a: self_matches.add(key)
    supported = set(); eligible = set(); missing = Counter(); groups = defaultdict(Counter)
    for eid, h, a, raw in fixtures:
        comp = ns['fixture_history_competition'](raw)
        if comp is None: continue
        supported.add(eid); groups[comp]['supported'] += 1
        nh, na = canon(comp, resolve(h)), canon(comp, resolve(a))
        if goals[comp] > 0 and min(counts[comp][nh], counts[comp][na]) >= minimum and nh != na:
            eligible.add(eid); groups[comp]['eligible'] += 1
        else:
            for orig, mapped in ((h, nh), (a, na)):
                if counts[comp][mapped] < minimum:
                    missing[(comp, orig, mapped, counts[comp][mapped])] += 1
    return supported, eligible, missing, groups, duplicates, self_matches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if not HELPER.is_file() or not DB.is_file():
        raise SystemExit('Place script beside src and data, after installing the first mapping patch.')
    from src.team_aliases import resolve_team
    from src.model import MIN_HISTORY_MATCHES
    source = HELPER.read_text(encoding='utf-8-sig')
    with sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True) as con:
        history = con.execute('SELECT competition, home_team, away_team, home_goals, away_goals, kickoff_utc FROM team_matches').fetchall()
        fixtures = con.execute("SELECT event_id, home_team, away_team, raw_json FROM fixtures WHERE status='not start'").fetchall()
    names = defaultdict(set)
    for comp, h, a, *_ in history: names[comp].update((h, a))
    candidate, added = build_candidate(source, names, resolve_team)
    old = audit(history, fixtures, namespace(source), resolve_team, MIN_HISTORY_MATCHES)
    new = audit(history, fixtures, namespace(candidate), resolve_team, MIN_HISTORY_MATCHES)
    print('Historical matches:', len(history), '| Prematch fixtures:', len(fixtures))
    print('New exact alias keys:', len(added))
    print('COMPETITION | SUPPORTED / BEFORE / AFTER')
    for comp, g in sorted(new[3].items()):
        print(f"{comp:24} {g['supported']:3} / {old[3][comp]['eligible']:3} / {g['eligible']:3}")
    print('Supported:', len(new[0]), '| Before:', len(old[1]), '| After:', len(new[1]))
    print('Newly eligible:', len(new[1]-old[1]), '| Lost:', len(old[1]-new[1]))
    print('Canonical duplicate groups:', len(new[4]), '| Canonical self-matches:', len(new[5]))
    for k in sorted(new[4] | new[5])[:20]: print('  CHECK:', k)
    print('Remaining team gaps:')
    for k, n in new[2].most_common(): print(' ', k, 'fixtures=', n)
    if old[0] != new[0] or old[1]-new[1] or new[4] or new[5]:
        raise SystemExit('BLOCKED: unexpected coverage loss, changed competition scope or canonical collision. No changes made.')
    if not args.apply:
        print('PREVIEW ONLY: database and source unchanged.'); return
    if not added:
        print('No new mapping keys to apply.'); return
    if HELPER.read_text(encoding='utf-8-sig') != source:
        raise SystemExit('Source changed during audit. No changes made.')
    backup = HELPER.with_name('fixture_identity.py.bak_alias_v2_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    shutil.copy2(HELPER, backup)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=HELPER.parent, delete=False) as f:
            tmp = Path(f.name); f.write(candidate)
        os.replace(tmp, HELPER)
    finally:
        if tmp and tmp.exists(): tmp.unlink()
    print('APPLIED: fixture_identity.py only. Backup:', backup)
    print('Database unchanged. No network, booking or Telegram requests.')


if __name__ == '__main__':
    main()
