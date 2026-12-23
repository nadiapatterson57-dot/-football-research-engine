"""
Longshot straight-win ACCA builder.

Selects home_win / away_win legs whose model probability falls in
[min_prob, max_prob], then greedily adds legs until the combined odds
reach the target. Does NOT touch the Over 1.5 flow.

Auto-widening:
  If the requested band produces fewer than MIN_LEGS_TARGET legs,
  the band is widened by 5 percentage points (both directions) and
  retried, up to the floor [0.50, 0.95].

Day window is LOCAL-time anchored (see collector.local_day_window_utc).
Double Chance is DISABLED from emitted markets until booking.py maps
marketId=10 / outcomeId for 1X and X2 on SportyBet.
"""

from datetime import datetime, timezone

from . import config
from .model import analyse
from .db import connect
from .acca import _latest_odds
from .markets import derive as derive_markets
from .collector import local_day_window_utc


MIN_PROB = 0.55
MAX_PROB = 0.92
FLOOR_MIN = 0.50
FLOOR_MAX = 0.95
WIDEN_STEP = 0.05
MIN_LEGS_TARGET = 10
DEFAULT_TARGET_ODDS = 200.0
MAX_LEGS = 30

# NOTE: Double Chance ("double_1x", "double_x2") is intentionally omitted
# until booking.py maps marketId=10 / outcomeId for 1X and X2 on SportyBet.
_MARKET_KINDS = ("home_win", "away_win")

_SELECTION_LABEL = {
    "home_win":  "Home",
    "away_win":  "Away",
    "double_1x": "1X",
    "double_x2": "X2",
}


def _kickoff_dt(row, con):
    if "_kickoff_dt" in row:
        return row["_kickoff_dt"]
    r = con.execute(
        "SELECT kickoff_utc FROM fixtures WHERE event_id=?",
        (row["event_id"],),
    ).fetchone()
    raw = r[0] if r else ""
    if not raw:
        row["_kickoff_dt"] = None
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        row["_kickoff_dt"] = None
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    row["_kickoff_dt"] = dt
    return dt


def _collect_candidates(con, rows, min_prob, max_prob):
    out = []
    for c in rows:
        p = c.get("probabilities")
        if not p:
            continue
        derived = derive_markets(p)
        combined_probs = {
            "home_win":  p.get("home_win"),
            "away_win":  p.get("away_win"),
            "double_1x": derived.get("double_1x"),
            "double_x2": derived.get("double_x2"),
        }
        for mk in _MARKET_KINDS:
            prob = combined_probs.get(mk)
            if prob is None or prob < min_prob or prob > max_prob:
                continue
            price = _latest_odds(con, c["event_id"], mk)
            if price is None:
                continue
            out.append({
                "event_id":   c["event_id"],
                "home_team":  c["home"],
                "away_team":  c["away"],
                "competition": c["competition"],
                "market":     mk,
                "selection":  _SELECTION_LABEL[mk],
                "probability": prob,
                "odds":       price,
            })
    return out


def _dedupe_by_fixture(candidates):
    by_fixture = {}
    for c in candidates:
        k = c["event_id"]
        if k not in by_fixture or c["probability"] > by_fixture[k]["probability"]:
            by_fixture[k] = c
    return sorted(
        by_fixture.values(),
        key=lambda x: x["probability"],
        reverse=True,
    )


def _apply_competition_cap(legs, cap):
    if cap is None or cap <= 0:
        return legs
    seen = {}
    out = []
    for leg in legs:
        comp = leg.get("competition") or ""
        if seen.get(comp, 0) >= cap:
            continue
        seen[comp] = seen.get(comp, 0) + 1
        out.append(leg)
    return out


def build_longshot(
    target_odds=DEFAULT_TARGET_ODDS,
    day_offset=None,
    min_prob=None,
    max_prob=None,
    auto_widen=True,
):
    lo_p = MIN_PROB if min_prob is None else min_prob
    hi_p = MAX_PROB if max_prob is None else max_prob
    cap = getattr(config, "MAX_LEGS_PER_COMPETITION", 1)

    window = local_day_window_utc(day_offset)
    rows = analyse()

    with connect() as con:
        if window is not None:
            lo, hi = window
            filtered = []
            for r in rows:
                k = _kickoff_dt(r, con)
                if k is not None and lo <= k < hi:
                    filtered.append(r)
            rows = filtered

        attempts = []
        cur_min, cur_max = lo_p, hi_p
        candidates = []
        while True:
            candidates = _dedupe_by_fixture(
                _collect_candidates(con, rows, cur_min, cur_max)
            )
            candidates = _apply_competition_cap(candidates, cap)
            attempts.append({
                "min": cur_min, "max": cur_max, "count": len(candidates),
            })
            if len(candidates) >= MIN_LEGS_TARGET or not auto_widen:
                break
            if cur_min <= FLOOR_MIN and cur_max >= FLOOR_MAX:
                break
            cur_min = max(FLOOR_MIN, round(cur_min - WIDEN_STEP, 2))
            cur_max = min(FLOOR_MAX, round(cur_max + WIDEN_STEP, 2))

    final_min = attempts[-1]["min"]
    final_max = attempts[-1]["max"]

    selected = []
    combined = 1.0
    for c in candidates:
        if len(selected) >= MAX_LEGS:
            break
        selected.append(c)
        combined *= c["odds"]
        if combined >= target_odds:
            break

    if not selected:
        return {
            "legs": [],
            "combined_odds": 0.0,
            "naive_probability": 0.0,
            "target_reached": False,
            "final_band": (final_min, final_max),
            "attempts": attempts,
        }

    naive = 1.0
    for c in selected:
        naive *= c["probability"]

    MIN_OUTPUT_LEGS = 5
    if len(selected) < MIN_OUTPUT_LEGS:
        return {
            "legs": [],
            "combined_odds": 0.0,
            "naive_probability": 0.0,
            "target_reached": False,
            "final_band": (final_min, final_max),
            "attempts": attempts,
            "suppressed": f"only {len(selected)} leg(s) found (min {MIN_OUTPUT_LEGS})",
        }    

    return {
        "legs": selected,
        "combined_odds": combined,
        "naive_probability": naive,
        "target_reached": combined >= target_odds,
        "final_band": (final_min, final_max),
        "attempts": attempts,
    }