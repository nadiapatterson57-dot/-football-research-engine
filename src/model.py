"""
Poisson goals model with strict evidence gating.

Design:
  * For each fixture in a predictable competition, resolve team names
    via team_aliases and look up historical matches in team_matches.
  * If either team has < MIN_HISTORY_MATCHES matches in that competition,
    skip the fixture. No fabrication. No defaults. No silent fallback.
  * Compute attack/defence strengths vs. competition average, then
    estimate Poisson goal parameters for home and away.
  * Home advantage is modelled ASYMMETRICALLY:
      - home goals scaled by +18%
      - away goals scaled by  -5%
    This matches observed real-football behaviour: the total goal
    expectation rises slightly for the home side, it is not a
    symmetric redistribution. The previous symmetric 1.15 / 1.15
    formulation inflated the swing to ~32% and produced implausible
    away lambdas on mismatched fixtures.
  * Derive:
      P(Over 1.5)  = 1 - P(h+a <= 1)
      P(Home win)  = sum P(h=i, a=j) for i > j
      P(Away win)  = sum P(h=i, a=j) for i < j
  * Compare to de-vigged market-implied probability from `odds`.
  * Store predictions with model_version="poisson_v1".
"""

from math import exp, factorial
from collections import defaultdict

from .db import connect
from .team_aliases import resolve_team, resolve_competition
from .fixture_identity import fixture_history_competition, canonical_history_team

MIN_HISTORY_MATCHES = 5
MAX_GOALS = 8  # truncation of Poisson sum; beyond 8 is negligible

# Asymmetric home advantage (empirically grounded; see module docstring).
HOME_ADVANTAGE_MULT_HOME = 1.18
HOME_ADVANTAGE_MULT_AWAY = 0.95

PROB_CAP = 0.95  # pathological outputs guard
PROB_FLOOR = 0.01


def _poisson_pmf(lam, k):
    if lam <= 0:
        return 0.0 if k > 0 else 1.0
    return exp(-lam) * (lam ** k) / factorial(k)


def _probabilities(lh, la):
    """Return (p_over_15, p_home_win, p_away_win)."""
    p_under_2 = 0.0
    p_home = 0.0
    p_away = 0.0
    for i in range(MAX_GOALS + 1):
        pi = _poisson_pmf(lh, i)
        for j in range(MAX_GOALS + 1):
            pj = _poisson_pmf(la, j)
            p = pi * pj
            if i + j <= 1:
                p_under_2 += p
            if i > j:
                p_home += p
            elif i < j:
                p_away += p
    p_over_15 = 1.0 - p_under_2
    return (
        min(max(p_over_15, PROB_FLOOR), PROB_CAP),
        min(max(p_home, PROB_FLOOR), PROB_CAP),
        min(max(p_away, PROB_FLOOR), PROB_CAP),
    )


def _team_strengths(con, fd_competition):
    """
    Return (strengths_dict, avg_goals_per_team_per_match).
    strengths_dict: team_name -> {"attack", "defence", "matches", "scored", "conceded"}
    """
    rows = con.execute("""
        SELECT home_team, away_team, home_goals, away_goals
        FROM team_matches WHERE competition=?
    """, (fd_competition,)).fetchall()
    stats = defaultdict(lambda: {"scored": 0, "conceded": 0, "matches": 0})
    total_goals = 0
    total_team_matches = 0
    for r in rows:
        h, a, hg, ag = r[0], r[1], r[2], r[3]
        h = canonical_history_team(fd_competition, h)
        a = canonical_history_team(fd_competition, a)
        if hg is None or ag is None:
            continue
        stats[h]["scored"] += hg
        stats[h]["conceded"] += ag
        stats[h]["matches"] += 1
        stats[a]["scored"] += ag
        stats[a]["conceded"] += hg
        stats[a]["matches"] += 1
        total_goals += hg + ag
        total_team_matches += 2
    if total_team_matches == 0:
        return {}, 0.0
    avg_per_team_match = total_goals / total_team_matches
    strengths = {}
    for team, s in stats.items():
        if s["matches"] == 0 or avg_per_team_match <= 0:
            continue
        attack = (s["scored"] / s["matches"]) / avg_per_team_match
        defence = (s["conceded"] / s["matches"]) / avg_per_team_match
        strengths[team] = {
            "attack": attack,
            "defence": defence,
            "matches": s["matches"],
            "scored": s["scored"],       # <--- NEW
            "conceded": s["conceded"],   # <--- NEW
        }
    return strengths, avg_per_team_match


def _market_probability(con, event_id, market_kind):
    """De-vig only complete, exact full-time markets."""
    from math import isfinite
    if market_kind == "over15":
        market = "Over/Under"
        expected = {"Over 1.5", "Under 1.5"}
    elif market_kind == "1x2":
        market = "1X2"
        expected = {"Home", "Draw", "Away"}
    else:
        return {}
    rows = con.execute(
        "SELECT selection, odds FROM odds WHERE event_id=? AND market=?",
        (event_id, market),
    ).fetchall()
    relevant = {}
    for selection, odds in rows:
        if selection not in expected:
            continue
        if selection in relevant or odds is None or not isfinite(odds) or odds <= 1:
            return {}
        relevant[selection] = 1.0 / odds
    if set(relevant) != expected:
        return {}
    total = sum(relevant.values())
    return {key: value / total for key, value in relevant.items()}


# frozen hybrid v2 production
from datetime import datetime, timezone
from collections import Counter
from math import isfinite
from .fixture_identity import COUNTRY_LEAGUES
import sys as _hybrid_sys

def _history_outcomes(hg, ag):
    return (int(hg + ag >= 2), int(hg > ag), int(hg == ag), int(hg < ag), int(hg >= ag), int(hg <= ag))

class _HybridHistory:
    def __init__(self):
        self.teams = defaultdict(lambda: [0, 0, 0])  # played, scored, conceded
        self.goals = self.played = 0
        self.outcomes = [0] * 6

    def add(self, h, a, hg, ag):
        for name, scored, conceded in ((h, hg, ag), (a, ag, hg)):
            s = self.teams[name]
            s[0] += 1
            s[1] += scored
            s[2] += conceded
        self.goals += hg + ag
        self.played += 1
        for i, y in enumerate(_history_outcomes(hg, ag)):
            self.outcomes[i] += y

    def predict(self, h, a, model):
        hs, aws = self.teams.get(h), self.teams.get(a)
        if not hs or not aws or min(hs[0], aws[0]) < model.MIN_HISTORY_MATCHES:
            return None
        avg = self.goals / (2 * self.played)
        if avg <= 0:
            return None
        # Same operation order and formulas as installed V1.
        ha, hd = (hs[1] / hs[0]) / avg, (hs[2] / hs[0]) / avg
        aa, ad = (aws[1] / aws[0]) / avg, (aws[2] / aws[0]) / avg
        lh = ha * ad * avg * model.HOME_ADVANTAGE_MULT_HOME
        la = aa * hd * avg * model.HOME_ADVANTAGE_MULT_AWAY
        po, ph, pa = model._probabilities(lh, la)
        pd = 1.0 - ph - pa
        clamp = lambda p: min(max(p, model.PROB_FLOOR), model.PROB_CAP)
        p = (po, ph, pd, pa, clamp(ph + pd), clamp(pa + pd))
        if any(not isfinite(x) or not 0 <= x <= 1 for x in p):
            raise ValueError(f'Invalid V1 probabilities: {p}; {h} vs {a}')
        # League-only baseline, using earlier dates; add-one smoothing for 1X2,
        # add-one binary smoothing for total goals; derive double chance.
        n = self.played
        bh, bd, ba = ((self.outcomes[i] + 1) / (n + 3) for i in (1, 2, 3))
        b = ((self.outcomes[0] + 1) / (n + 2), bh, bd, ba, bh + bd, ba + bd)
        return p, b

def _load_prior_rows(con, canonical, supported, cutoff):
    # Holdout scores are not selected. Match-day strings are used because CSV
    # history records dates at midnight, not verified actual kickoff times.
    sql = '''SELECT event_id,competition,home_team,away_team,home_goals,away_goals,kickoff_utc
             FROM team_matches WHERE substr(kickoff_utc,1,10) < ? OR kickoff_utc IS NULL'''
    rows, seen = [], {}
    audit = Counter()
    for eid,comp,h,a,hg,ag,stamp in con.execute(sql,(cutoff.isoformat(),)):
        if comp not in supported:
            audit['unsupported competition'] += 1
            continue
        try:
            if not isinstance(stamp,str):
                raise ValueError('missing date')
            day = datetime.fromisoformat(stamp.replace('Z','+00:00')).date()
        except (ValueError,TypeError):
            audit['invalid date'] += 1
            continue
        if day >= cutoff:
            raise AssertionError('Holdout row loaded')
        if not isinstance(h,str) or not h.strip() or not isinstance(a,str) or not a.strip():
            audit['invalid team'] += 1
            continue
        if type(hg) is not int or type(ag) is not int or min(hg,ag)<0:
            audit['invalid or missing score'] += 1
            continue
        h,a = canonical(comp,h),canonical(comp,a)
        if h==a:
            raise ValueError(f'Canonical self-match: {eid} {comp} {h}')
        key=(day,comp,h,a)
        if key in seen:
            if seen[key] != (hg,ag):
                raise ValueError(f'Conflicting historical duplicate: {key}')
            audit['exact duplicate skipped'] += 1
            continue
        seen[key]=(hg,ag)
        rows.append((*key,hg,ag))
    rows.sort(key=lambda r:r[:4])
    return rows,audit

def _frozen_blend(p, b):
    # Identical Over 1.5 blend to the development candidate. All remaining
    # probabilities, including existing DC clamps, are unchanged V1.
    return ((p[0]+b[0])/2, *p[1:])

MODEL_VERSION = "hybrid_v2"


def _analyse_at(con, now, max_age):
    supported = {league for mapping in COUNTRY_LEAGUES.values() for league in mapping.values()}
    rows, audit = _load_prior_rows(con, canonical_history_team, supported, now.date())
    histories = defaultdict(_HybridHistory)
    for day, comp, h, a, hg, ag in rows:
        if day >= now.date():
            raise RuntimeError("History cutoff violation")
        histories[comp].add(h, a, hg, ag)
    fixtures = con.execute("""
        SELECT event_id, competition, home_team, away_team, raw_json
        FROM fixtures WHERE status='not start'
        AND julianday(kickoff_utc)>julianday(?)
        AND julianday(updated_at) BETWEEN julianday(?,?) AND julianday(?)
        ORDER BY event_id
    """, (now.isoformat(), now.isoformat(), f"-{max_age} minutes", now.isoformat())).fetchall()
    results = []
    model = _hybrid_sys.modules[__name__]
    for event_id, comp, home, away, raw in fixtures:
        result = dict(event_id=event_id, home=home, away=away, competition=comp,
                      status="no history", probabilities=None, reason=None)
        fd_comp = fixture_history_competition(raw)
        if fd_comp is None:
            result["reason"] = "unsupported or unidentified country/tournament"
        else:
            h, a = (canonical_history_team(fd_comp, resolve_team(t)) for t in (home, away))
            if h == a:
                raise RuntimeError(f"Canonical fixture self-match: {event_id}")
            hist = histories[fd_comp]
            hs, aws = hist.teams.get(h), hist.teams.get(a)
            if not hs or not aws or hist.goals <= 0:
                result["reason"] = "team(s) not in usable historical data for this competition"
            elif min(hs[0], aws[0]) < MIN_HISTORY_MATCHES:
                result["status"] = "insufficient history"
                result["reason"] = f"home={hs[0]} away={aws[0]} matches < {MIN_HISTORY_MATCHES}"
            else:
                p, b = hist.predict(h, a, model)
                q = _frozen_blend(p, b)
                if any(not isfinite(x) or not 0 <= x <= 1 for x in q):
                    raise ValueError("Invalid hybrid probabilities")
                # Preserve the existing public probability keys and market layout.
                result["status"] = "modelled"
                result["probabilities"] = {
                    "over15": q[0], "home_win": q[1], "away_win": q[3],
                    "double_1x": q[4], "double_x2": q[5],
                    "_market": {kind: _market_probability(con, event_id, kind)
                                for kind in ("over15", "1x2")},
                    "_reasons": {
                        "over15": (f"Poisson V1 {p[0]:.1%}; smoothed prior league rate {b[0]:.1%}; "
                                   f"equal-weight hybrid {q[0]:.1%}."),
                        "home_win": f"Dated V1; prior matches: {home} {hs[0]}, {away} {aws[0]}.",
                        "away_win": f"Dated V1; prior matches: {home} {hs[0]}, {away} {aws[0]}."
                    }
                }
        results.append(result)
    return results


def analyse():
    """Frozen hybrid; prior calendar dates only, current snapshot eligibility."""
    from os import environ
    max_age = int(environ.get("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES", "30"))
    if not 1 <= max_age <= 1440:
        raise ValueError("FIXTURE_SNAPSHOT_MAX_AGE_MINUTES must be 1..1440")
    now = datetime.now(timezone.utc)
    with connect() as con:
        # Keep fixtures, odds and history on a consistent read snapshot.
        if not con.in_transaction:
            con.execute("BEGIN")
        return _analyse_at(con, now, max_age)
