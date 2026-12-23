import sqlite3

c = sqlite3.connect("data/real_football.db")
cur = c.cursor()

pred_comps = (
    "Premier League", "Championship", "Brasileiro Serie A",
    "Bundesliga", "Ligue 1", "Serie A", "Eredivisie",
    "La Liga", "Primeira Liga", "UEFA Champions League",
)
q = ",".join("?" * len(pred_comps))
sb = cur.execute(
    f"SELECT home_team FROM fixtures WHERE competition IN ({q}) "
    f"UNION SELECT away_team FROM fixtures WHERE competition IN ({q})",
    pred_comps + pred_comps,
).fetchall()
sb = {r[0] for r in sb}

fd_comps = (
    "Premier League", "Championship", "Campeonato Brasileiro Série A",
    "Bundesliga", "Ligue 1", "Serie A", "Eredivisie",
    "Primera Division", "Primeira Liga", "UEFA Champions League",
)
q2 = ",".join("?" * len(fd_comps))
fd = cur.execute(
    f"SELECT home_team FROM team_matches WHERE competition IN ({q2}) "
    f"UNION SELECT away_team FROM team_matches WHERE competition IN ({q2})",
    fd_comps + fd_comps,
).fetchall()
fd = {r[0] for r in fd}

print("SportyBet predictable teams:", len(sb))
print("FD history teams (matching comps):", len(fd))
print("Exact matches:", len(sb & fd))
print()
print("--- ALL SportyBet predictable teams (sorted) ---")
for n in sorted(sb):
    print(n)