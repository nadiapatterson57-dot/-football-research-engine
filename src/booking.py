"""
SportyBet booking code generator.

Uses SportyBet's own web API endpoint:
    POST /api/{region}/orders/share
Anonymous, non-staking. Creates a shareable booking code only.
"""

import requests
from . import config


class BookingError(RuntimeError):
    pass


_MARKET_MAP = {
    "over15":   ("18", "total=1.5", "12"),
    "home_win": ("1",  "",          "1"),
    "away_win": ("1",  "",          "3"),
}


def build_selections(legs):
    """Convert legs (with 'market' and 'event_id') into SportyBet selections."""
    selections = []
    for leg in legs:
        mk = leg.get("market")
        if mk not in _MARKET_MAP:
            raise BookingError(f"unsupported market: {mk}")
        mid, spec, oid = _MARKET_MAP[mk]
        selections.append({
            "eventId":   leg["event_id"],
            "marketId":  mid,
            "specifier": spec,
            "outcomeId": oid,
        })
    return selections


def create_booking_code(legs):
    """POST selections to SportyBet share endpoint. Returns shareCode/URL/deadline."""
    selections = build_selections(legs)
    if not selections:
        raise BookingError("no selections to book")

    url = f"{config.BASE_URL}/api/{config.REGION}/orders/share"
    headers = {
        "Accept":          "application/json",
        "Content-Type":    "application/json",
        "Current-Country": config.COUNTRY,
        "Origin":          config.BASE_URL,
        "Referer":         config.BASE_URL + "/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/130 Safari/537.36"
        ),
    }
    payload = {"selections": selections}

    try:
        r = requests.post(url, json=payload, headers=headers, timeout=config.TIMEOUT)
    except requests.RequestException as e:
        raise BookingError(f"request failed: {e}")

    if r.status_code >= 400:
        raise BookingError(f"HTTP {r.status_code}: {r.text[:500]}")

    try:
        data = r.json()
    except ValueError:
        raise BookingError(f"non-JSON response: {r.text[:500]}")

    biz = data.get("bizCode")
    if biz not in (None, 10000):
        raise BookingError(
            f"bizCode={biz}: {data.get('message') or data.get('innerMsg') or 'unknown'}"
        )

    d = data.get("data") or {}
    share_code = d.get("shareCode")
    if not share_code:
        raise BookingError(f"no shareCode in response: {r.text[:500]}")

    return {
        "shareCode": share_code,
        "shareURL":  d.get("shareURL"),
        "deadline":  d.get("deadline"),
        "raw":       d,
    }