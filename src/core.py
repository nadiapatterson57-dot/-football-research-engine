"""
Core straight-win ACCA builder.

Strict 70%-92% probability band. No auto-widen.
Produces 1-5 legs per day typically. These are real value bets,
not lottery tickets. Use when you want high-confidence ACCAs.

Day window is LOCAL-time anchored (see collector.local_day_window_utc),
not UTC.
"""

from datetime import datetime, timezone

from .model import analyse
from .db import connect
from .acca import _latest_odds
from .collector import local_day_window_utc


MIN_PROB = 0.70
MAX_PROB = 0.92
MAX_LEGS = 10


def _kickoff(row, con):
    if "_kickoff" in row:
        return row["_kickoff"]
    r = con.execute(
        "SELECT kickoff_utc FROM fixtures WHERE event_id=?",
        (row["event_id"],),
    ).fetchone()
    row["_kickoff"] = r[0] if r else ""
    return row["_kickoff"]


def _kickoff_dt(row, con):
    """Parse the stored ISO string into a tz-aware UTC datetime, or None."""
    raw = _kickoff(row, con)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_core(day_offset=None):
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

        candidates = []
        for c in rows:
            p = c.get("probabilities")
            if not p:
                continue
            for mk in ("home_win", "away_win"):
                prob = p.get(mk)
                if prob is None or prob < MIN_PROB or prob > MAX_PROB:
                    continue
                price = _latest_odds(con, c["event_id"], mk)
                if price is None:
                    continue
                candidates.append({
                    "event_id":   c["event_id"],
                    "home_team":  c["home"],
                    "away_team":  c["away"],
                    "competition": c["competition"],
                    "market":     mk,
                    "selection":  "Home" if mk == "home_win" else "Away",
                    "probability": prob,
                    "odds":       price,
                })

    by_fixture = {}
    for c in candidates:
        k = c["event_id"]
        if k not in by_fixture or c["probability"] > by_fixture[k]["probability"]:
            by_fixture[k] = c
    candidates = sorted(
        by_fixture.values(),
        key=lambda x: x["probability"],
        reverse=True,
    )[:MAX_LEGS]

    if not candidates:
        return {
            "legs": [],
            "combined_odds": 0.0,
            "naive_probability": 0.0,
            "band": (MIN_PROB, MAX_PROB),
        }

    combined = 1.0
    naive = 1.0
    for c in candidates:
        combined *= c["odds"]
        naive *= c["probability"]

    return {
        "legs": candidates,
        "combined_odds": combined,
        "naive_probability": naive,
        "band": (MIN_PROB, MAX_PROB),
    }