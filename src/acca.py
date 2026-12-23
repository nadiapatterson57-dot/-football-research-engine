"""
ACCA builder.

Design:
  * Consume analyse() output from the model.
  * Filter by MIN_SELECTION_PROBABILITY (config, default 0.60).
  * Allow up to MAX_LEGS_PER_FIXTURE legs per fixture — e.g. one match
    outcome + one goals market. This avoids duplicating the same
    single market while still expanding the pool for longer ACCAs.
  * Cap at MAX_ACCA_LEGS (config, default 15).
  * Combined odds = product.
  * Combined probability = naive product of individual probabilities,
    explicitly labelled as such. Real correlation is not modelled.
  * Odds come from the latest odds snapshot in the DB. If no matching
    odds are found, the leg is dropped.

Double Chance (1X / X2) is derived in markets.py and is available to
this builder, but is currently DISABLED from the emitted market kinds
because booking.py does not yet map the SportyBet marketId/outcomeId
for Double Chance. Re-enable by adding "double_1x" / "double_x2" to
_candidate_market_kinds() once booking.py is patched.
"""

from collections import defaultdict

from . import config
from .db import connect
from .model import analyse
from .markets import derive as derive_markets


_MARKET_LIKE = {
    "over15":       "%Over/Under%",
    "home_win":     "%1X2%",
    "away_win":     "%1X2%",
    "double_1x":    "%Double Chance%",
    "double_x2":    "%Double Chance%",
}
_SELECTION_LIKE = {
    "over15":       "Over 1.5",
    "home_win":     "Home",
    "away_win":     "Away",
    "double_1x":    "1X",
    "double_x2":    "X2",
}


def _latest_odds(con, event_id, market_kind):
    if market_kind == "over15":
        rows = con.execute("""
            SELECT selection, odds FROM odds
            WHERE event_id=? AND market LIKE '%Over/Under%'
              AND selection LIKE '%Over 1.5%'
            ORDER BY captured_at DESC
        """, (event_id,)).fetchall()
    elif market_kind == "home_win":
        rows = con.execute("""
            SELECT selection, odds FROM odds
            WHERE event_id=? AND market LIKE '%1X2%'
              AND selection LIKE '%Home%'
            ORDER BY captured_at DESC
        """, (event_id,)).fetchall()
    elif market_kind == "away_win":
        rows = con.execute("""
            SELECT selection, odds FROM odds
            WHERE event_id=? AND market LIKE '%1X2%'
              AND selection LIKE '%Away%'
            ORDER BY captured_at DESC
        """, (event_id,)).fetchall()
    elif market_kind == "double_1x":
        rows = con.execute("""
            SELECT selection, odds FROM odds
            WHERE event_id=? AND market LIKE '%Double Chance%'
              AND selection LIKE '%1X%'
            ORDER BY captured_at DESC
        """, (event_id,)).fetchall()
    elif market_kind == "double_x2":
        rows = con.execute("""
            SELECT selection, odds FROM odds
            WHERE event_id=? AND market LIKE '%Double Chance%'
              AND selection LIKE '%X2%'
            ORDER BY captured_at DESC
        """, (event_id,)).fetchall()
    else:
        return None
    if not rows:
        return None
    sel, price = rows[0]
    if price and price > 1:
        return float(price)
    return None


def _apply_competition_cap(legs, cap):
    """
    Keep at most `cap` legs per competition, preserving the highest-
    probability legs first. `legs` is assumed pre-sorted by probability desc.
    """
    if cap is None or cap <= 0:
        return legs
    seen = defaultdict(int)
    out = []
    for leg in legs:
        comp = leg.get("competition") or ""
        if seen[comp] >= cap:
            continue
        seen[comp] += 1
        out.append(leg)
    return out


def _candidate_market_kinds():
    """
    Markets that this builder is allowed to emit, in priority order.

    NOTE: Double Chance ("double_1x", "double_x2") is intentionally omitted
    until booking.py maps marketId=10 / outcomeId for 1X and X2 on SportyBet.
    Re-add them here to re-enable Double Chance in ACCA slips.
    """
    return ("over15", "home_win", "away_win")


def build():
    candidates = analyse()
    cap = getattr(config, "MAX_LEGS_PER_COMPETITION", 1)
    with connect() as con:
        legs_by_fixture = {}
        for c in candidates:
            p = c.get("probabilities")
            if not p:
                continue

            derived = derive_markets(p)
            combined_probs = {
                "over15":    p.get("over15"),
                "home_win":  p.get("home_win"),
                "away_win":  p.get("away_win"),
                "double_1x": derived.get("double_1x"),
                "double_x2": derived.get("double_x2"),
            }

            fixture_legs = []
            for market_kind in _candidate_market_kinds():
                prob = combined_probs.get(market_kind)
                if prob is None or prob < config.MIN_SELECTION_PROBABILITY:
                    continue
                price = _latest_odds(con, c["event_id"], market_kind)
                if price is None:
                    continue
                fixture_legs.append({
                    "event_id":   c["event_id"],
                    "home_team":  c["home"],
                    "away_team":  c["away"],
                    "competition": c["competition"],
                    "market":     market_kind,
                    "selection":  _SELECTION_LIKE[market_kind],
                    "probability": prob,
                    "odds":       price,
                })
            if fixture_legs:
                fixture_legs.sort(key=lambda x: x["probability"], reverse=True)
                legs_by_fixture[c["event_id"]] = fixture_legs[: config.MAX_LEGS_PER_FIXTURE]

        all_legs = []
        for fixture_legs in legs_by_fixture.values():
            all_legs.extend(fixture_legs)

        all_legs.sort(key=lambda x: x["probability"], reverse=True)
        all_legs = all_legs[: config.MAX_ACCA_LEGS]
        all_legs = _apply_competition_cap(all_legs, cap)

        if not all_legs:
            return {
                "legs": [],
                "combined_odds": 0.0,
                "independence_probability": 0.0,
                "warning": "No selections passed the probability threshold.",
            }

        combined_odds = 1.0
        independence = 1.0
        for leg in all_legs:
            combined_odds *= leg["odds"]
            independence *= leg["probability"]

        warning = (
            f"Naive independence assumption applied to a {len(all_legs)}-leg ACCA. "
            "Real ACCA probability is lower when legs are positively correlated "
            "(e.g. multiple home wins on the same matchday, or two legs from the "
            "same fixture). Competition cap is applied "
            f"(max {cap} leg(s) per competition) to reduce league-level correlation. "
            f"Treat the independence figure as a ceiling, not a promise."
        )
        return {
            "legs": all_legs,
            "combined_odds": combined_odds,
            "independence_probability": independence,
            "warning": warning,
        }