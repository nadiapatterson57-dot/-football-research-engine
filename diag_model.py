import sqlite3
from src.db import connect
from src.model import (
    _team_strengths,
    HOME_ADVANTAGE_MULT_HOME,
    HOME_ADVANTAGE_MULT_AWAY,
)
from src.team_aliases import resolve_team, resolve_competition

con = connect()
for label, comp, home, away in [
    ("Chelsea vs Palace",    "Premier League", "Chelsea", "Crystal Palace"),
    ("Brentford vs Arsenal", "Premier League", "Brentford", "Arsenal"),
    ("PSG vs Lorient",       "Ligue 1",        "PSG", "Lorient"),
    ("Inter vs Genoa",       "Serie A",        "Inter", "Genoa"),
]:
    fd_comp = resolve_competition(comp)
    h = resolve_team(home)
    a = resolve_team(away)
    strengths, avg = _team_strengths(con, fd_comp)
    if h not in strengths or a not in strengths:
        print(f"{label}: MISSING ({h} or {a})")
        continue
    hs, as_ = strengths[h], strengths[a]
    lh = hs["attack"] * as_["defence"] * avg * HOME_ADVANTAGE_MULT_HOME
    la = as_["attack"] * hs["defence"] * avg * HOME_ADVANTAGE_MULT_AWAY
    print(f"{label}")
    print(f"  home attack={hs['attack']:.3f} defence={hs['defence']:.3f} matches={hs['matches']}")
    print(f"  away attack={as_['attack']:.3f} defence={as_['defence']:.3f} matches={as_['matches']}")
    print(f"  league avg goals/team/match = {avg:.3f}")
    print(f"  lambda_home={lh:.3f}  lambda_away={la:.3f}")
    print(f"  multipliers: home x{HOME_ADVANTAGE_MULT_HOME}  away x{HOME_ADVANTAGE_MULT_AWAY}")