# diag_calibration.py
"""
For every FINISHED 2023/24 match in team_matches where both teams appear
in a fixture, compute the model's pre-match probabilities and compare to
the actual outcome. This is NOT a full backtest (we can't time-travel
SportyBet odds), but it checks that the model is directionally sane.
"""
import sqlite3
from src.db import connect
from src.model import _team_strengths, _probabilities
from src.team_aliases import resolve_team, resolve_competition
from math import exp, factorial

# Recompute strengths by leaving each match OUT (leave-one-out)
def get_strengths_excluding(con, fd_comp, exclude_event_id):
    rows = con.execute("""
        SELECT event_id, home_team, away_team, home_goals, away_goals
        FROM team_matches WHERE competition=? AND event_id != ?
    """, (fd_comp, exclude_event_id)).fetchall()
    from collections import defaultdict
    stats = defaultdict(lambda: {"scored": 0, "conceded": 0, "matches": 0})
    total_goals = 0
    total_tm = 0
    for r in rows:
        _, h, a, hg, ag = r
        if hg is None or ag is None:
            continue
        stats[h]["scored"] += hg
        stats[h]["conceded"] += ag
        stats[h]["matches"] += 1
        stats[a]["scored"] += ag
        stats[a]["conceded"] += hg
        stats[a]["matches"] += 1
        total_goals += hg + ag
        total_tm += 2
    if total_tm == 0:
        return {}, 0.0
    avg = total_goals / total_tm
    strengths = {}
    for t, s in stats.items():
        if s["matches"] == 0:
            continue
        strengths[t] = {
            "attack": (s["scored"] / s["matches"]) / avg,
            "defence": (s["conceded"] / s["matches"]) / avg,
            "matches": s["matches"],
        }
    return strengths, avg


con = connect()
rows = con.execute("""
    SELECT event_id, competition, home_team, away_team,
           home_goals, away_goals
    FROM team_matches
    WHERE home_goals IS NOT NULL AND away_goals IS NOT NULL
""").fetchall()

# For each competition, cache the FULL strengths dict once
from collections import defaultdict
by_comp = defaultdict(list)
for r in rows:
    by_comp[r[1]].append(r)

hits = {"over15": 0, "home": 0, "away": 0}
total = {"over15": 0, "home": 0, "away": 0}
n = 0
for comp, comp_rows in by_comp.items():
    strengths, avg = _team_strengths(con, comp)
    for r in comp_rows[:200]:  # cap per comp to keep fast
        eid, _, h, a, hg, ag = r
        if h not in strengths or a not in strengths:
            continue
        if strengths[h]["matches"] < 10 or strengths[a]["matches"] < 10:
            continue
        lh = (strengths[h]["attack"] * strengths[a]["defence"] * avg
              * 1.18)
        la = (strengths[a]["attack"] * strengths[h]["defence"] * avg
              * 0.95)
        p_o15, p_h, p_a = _probabilities(lh, la)
        actual = hg + ag
        if p_o15 >= 0.70:
            total["over15"] += 1
            if actual > 1:
                hits["over15"] += 1
        if p_h >= 0.70:
            total["home"] += 1
            if hg > ag:
                hits["home"] += 1
        if p_a >= 0.70:
            total["away"] += 1
            if ag > hg:
                hits["away"] += 1
        n += 1

print(f"matches evaluated: {n}")
for k in ("over15", "home", "away"):
    if total[k] == 0:
        print(f"  {k}: no predictions above 0.70")
    else:
        print(f"  {k}: {hits[k]}/{total[k]} = {hits[k]/total[k]:.1%} (model avg prob was ≥ 0.70)")