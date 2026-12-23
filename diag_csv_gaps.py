import sqlite3
from src.db import connect
from src.team_aliases import resolve_team, resolve_competition
from src.model import _team_strengths

con = connect()

# 1. What distinct team names did the CSV add?
print("=== team_matches teams by source (CSV only, first 40) ===")
csv_teams = [r[0] for r in con.execute(
    "SELECT DISTINCT home_team FROM team_matches WHERE source='football-data.co.uk' "
    "UNION SELECT DISTINCT away_team FROM team_matches WHERE source='football-data.co.uk'"
).fetchall()]
csv_teams = sorted(csv_teams)
print(f"Total CSV teams: {len(csv_teams)}")
for t in csv_teams[:40]:
    print(f"  {t}")

# 2. Which PL/Serie A/Bundesliga/Ligue1/Championship fixtures have BOTH teams
#    resolvable in the same competition bucket?
comps = ('Premier League', 'Bundesliga', 'Serie A', 'Ligue 1', 'Primera Division', 'Championship', 'Eredivisie', 'Primeira Liga')
q = ','.join('?' * len(comps))
fixtures = con.execute(
    f"SELECT event_id, competition, home_team, away_team FROM fixtures "
    f"WHERE status='not start' AND competition IN ({q})", comps
).fetchall()

print(f"\n=== Fixtures in covered competitions: {len(fixtures)} ===")
modelled = 0
no_history_samples = []
for f in fixtures:
    eid, comp, home, away = f[0], f[1], f[2], f[3]
    fd_comp = resolve_competition(comp)
    home_fd = resolve_team(home)
    away_fd = resolve_team(away)
    strengths, avg = _team_strengths(con, fd_comp)
    if home_fd in strengths and away_fd in strengths:
        if strengths[home_fd]["matches"] >= 5 and strengths[away_fd]["matches"] >= 5:
            modelled += 1
        else:
            no_history_samples.append((comp, home, away, "insufficient", home_fd, strengths[home_fd]["matches"], away_fd, strengths[away_fd]["matches"]))
    else:
        no_history_samples.append((comp, home, away, "missing", home_fd, home_fd in strengths, away_fd, away_fd in strengths))

print(f"Would model: {modelled}")
print(f"\n=== Why the rest fail (first 30) ===")
for s in no_history_samples[:30]:
    print(f"  {s[0]:20} | {s[1]:25} vs {s[2]:25} | {s[3]}")
    print(f"      home: {s[4]!r} (in_strengths={s[5] if s[3]=='insufficient' else s[5]})")
    print(f"      away: {s[6]!r} (in_strengths={s[7] if s[3]=='insufficient' else s[7]})")