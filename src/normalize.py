import json
from datetime import datetime, timezone


# ---------------------------------------------------------------
# Status canonicalisation
# ---------------------------------------------------------------
# SportyBet has been observed returning prematch status as:
#   status      : 0  (int)  OR  "Not start"  (str)
#   matchStatus : "Not start" / "NOT_STARTED" / "prematch" / ... or None
# We canonicalise to a single lowercase token and then match
# against an explicit allowlist / rejectlist. Unknown -> reject.
# ---------------------------------------------------------------

_PREMATCH = {
    "0",
    "not start",
    "not started",
    "not started yet",
    "prematch",
    "pre match",
    "upcoming",
    "scheduled",
}

_REJECTED = {
    "live",
    "in play",
    "inplay",
    "started",
    "playing",
    "finished",
    "ended",
    "settled",
    "cancelled",
    "canceled",
    "postponed",
    "abandoned",
    "suspended",
    "interrupted",
    "delayed",
    "walkover",
    "awarded",
    "1",
    "2",
    "3",
    "4",
}

# All prematch tokens map to ONE canonical stored value.
_PREMATCH_ALIASES = {
    "0": "not start",
    "not start": "not start",
    "not started": "not start",
    "not started yet": "not start",
    "prematch": "not start",
    "pre match": "not start",
    "upcoming": "not start",
    "scheduled": "not start",
}


def _canon_status(value):
    """Return a canonical lowercase status token, or '' if empty."""
    if value is None:
        return ""
    s = str(value).strip().lower()
    # collapse underscores / hyphens / multiple spaces into single space
    for ch in ("_", "-"):
        s = s.replace(ch, " ")
    s = " ".join(s.split())
    return s


def _classify_status(event):
    """
    Return (canonical_status, is_prematch).

    Preference order: matchStatus first (observed to be more descriptive),
    then status. If either field yields a prematch token, accept.
    If either field yields an explicit reject token, reject.
    Unrecognized / empty -> reject (is_prematch=False).
    Canonical status is always a friendly token, never a raw code.
    """
    candidates = []
    for key in ("matchStatus", "status"):
        c = _canon_status(event.get(key))
        if c:
            candidates.append(c)

    if not candidates:
        return "", False

    if any(c in _REJECTED for c in candidates):
        # Return the first non-empty token as-is for debugging.
        return candidates[0], False

    for c in candidates:
        if c in _PREMATCH_ALIASES:
            return _PREMATCH_ALIASES[c], True

    # Unknown token(s) -> do not guess
    return candidates[0], False


# ---------------------------------------------------------------
# Kickoff parsing
# ---------------------------------------------------------------

def _parse_kickoff(ts):
    if ts is None:
        return None
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    # Heuristic: milliseconds timestamps are ~1.7e12 in the 2020s.
    # 10**12 safely separates seconds from milliseconds.
    if ts > 10**12:
        ts = ts / 1000.0
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


# ---------------------------------------------------------------
# Public API
# ---------------------------------------------------------------

def normalize(e):
    eid = e.get("eventId") or e.get("id")
    ts = (
        e.get("estimateStartTime")
        or e.get("startTime")
        or e.get("startTimestamp")
    )
    kickoff = _parse_kickoff(ts)

    canonical_status, is_prematch = _classify_status(e)

    return {
        "event_id": eid,
        "competition": e.get("_competition", "Unknown"),
        "home": e.get("homeTeamName") or (e.get("homeTeam") or {}).get("name"),
        "away": e.get("awayTeamName") or (e.get("awayTeam") or {}).get("name"),
        "kickoff": kickoff,
        "status": canonical_status,        # canonical token, e.g. "not start"
        "is_prematch": is_prematch,        # authoritative gate for collector
        "raw": json.dumps(e, ensure_ascii=False, default=str),
        "markets": e.get("markets") or [],
    }


def odds_rows(eid, markets):
    """Accept only complete, active standard full-time markets; preserve DB labels."""
    from math import isfinite
    from decimal import Decimal, InvalidOperation
    groups = {}
    ambiguous = set()
    for m in markets or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id", ""))
        name = m.get("desc")
        spec = m.get("specifier") or ""
        if mid == "1" and name == "1X2" and spec == "":
            key = (name, "")
            expected = {"Home", "Draw", "Away"}
        elif mid == "18" and name == "Over/Under" and isinstance(spec, str) and spec.startswith("total="):
            try:
                total = Decimal(spec[6:])
                if not total.is_finite() or total < 0 or total > 50 or total % Decimal("0.5") != 0:
                    continue
                line = format(total.normalize(), "f")
            except (InvalidOperation, ValueError):
                continue
            key = (name, line)
            expected = {"Over " + line, "Under " + line}
        else:
            continue
        if key in groups:
            ambiguous.add(key)
            continue
        groups[key] = []
        if str(m.get("status")) != "0" or m.get("banned") is not False:
            continue
        prices = {}
        valid = True
        for o in m.get("outcomes") or []:
            if not isinstance(o, dict) or str(o.get("isActive")) != "1":
                valid = False
                break
            label = o.get("desc")
            try:
                price = float(o.get("odds"))
            except (ValueError, TypeError, OverflowError):
                valid = False
                break
            if label not in expected or label in prices or not isfinite(price) or price <= 1:
                valid = False
                break
            prices[label] = price
        if valid and set(prices) == expected:
            groups[key] = [(eid, name, label, price) for label, price in prices.items()]
    return [row for key, rows in groups.items() if key not in ambiguous for row in rows]
