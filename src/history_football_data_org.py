"""
football-data.org v4 historical results importer.

Design notes
------------
* Read-only against the public API. Free tier: 10 req/min.
* One request per (competition, season). Each response returns every
  FINISHED match for that season in one JSON array, so this is cheap.
* Upsert into team_matches keyed on event_id (UNIQUE in schema).
* We prefix ids with "fd_" so they cannot collide with SportyBet's
  "sr:match:..." ids if team_matches is ever co-populated.
* Team names are stored EXACTLY as football-data.org returns them.
  No normalisation, no guessing. Phase 4 will build an alias table
  from evidence, not assumptions.
"""

import os
import time
from typing import Iterable

import requests
from dotenv import load_dotenv

from .db import connect

load_dotenv()

BASE_URL = "https://api.football-data.org/v4"
DEFAULT_COMPETITIONS = ("PL", "BL1", "SA", "PD", "FL1", "CL", "ELC", "DED", "PPL", "BSA")
DEFAULT_SEASONS = (2023,)

# Free tier: 10 req/min -> 6 s between requests to stay comfortably under.
# The X-RequestCounter-Reset header, when present, is respected on 429.
MIN_INTERVAL_SECONDS = 6.0
MAX_RETRIES = 4
TIMEOUT = 30


class FootballDataOrgError(RuntimeError):
    pass


def _token() -> str:
    tok = os.getenv("FOOTBALL_DATA_ORG_TOKEN")
    if not tok:
        raise FootballDataOrgError(
            "FOOTBALL_DATA_ORG_TOKEN is not set in .env"
        )
    return tok


def _fetch_season(competition_code: str, season_year: int) -> list[dict]:
    url = f"{BASE_URL}/competitions/{competition_code}/matches"
    params = {"season": season_year, "status": "FINISHED"}
    headers = {"X-Auth-Token": _token()}
    last_err = None
    for attempt in range(MAX_RETRIES):
        try:
            r = requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
            if r.status_code == 429:
                reset = r.headers.get("X-RequestCounter-Reset")
                wait = min(float(reset), 60.0) if reset and reset.isdigit() else 30.0
                time.sleep(wait)
                continue
            if r.status_code == 403:
                raise FootballDataOrgError(
                    "403 Forbidden: token rejected or competition not on free tier"
                )
            r.raise_for_status()
            data = r.json()
            return data.get("matches", []) or []
        except FootballDataOrgError:
            raise
        except (requests.RequestException, ValueError) as e:
            last_err = e
            if attempt < MAX_RETRIES - 1:
                time.sleep(2 ** attempt)
    raise FootballDataOrgError(
        f"fetch failed for {competition_code}/{season_year}: {last_err}"
    )


def _match_row(m: dict) -> tuple | None:
    """Return a team_matches tuple or None if the match is unusable."""
    try:
        mid = m["id"]
        utc = m["utcDate"]
        comp = m["competition"]
        home = m["homeTeam"]["name"]
        away = m["awayTeam"]["name"]
        ft = m.get("score", {}).get("fullTime", {}) or {}
        hg, ag = ft.get("home"), ft.get("away")
    except (KeyError, TypeError):
        return None
    if mid is None or not utc or not home or not away:
        return None
    if not isinstance(hg, int) or not isinstance(ag, int):
        return None  # abandoned / postponed / not actually finished
    if hg < 0 or ag < 0:
        return None
    return (
        f"fd_{mid}",
        comp.get("name") or comp.get("code") or "",
        home,
        away,
        hg,
        ag,
        utc,
        "football-data.org",
    )


def import_competition_seasons(
    competition_code: str,
    seasons: Iterable[int],
    *,
    verbose: bool = True,
) -> dict:
    """Fetch (competition, season) pairs and upsert into team_matches."""
    fetched = inserted_or_updated = rejected = 0
    last_call = 0.0
    with connect() as con:
        for season in seasons:
            # Rate limit: enforce MIN_INTERVAL between requests
            gap = time.monotonic() - last_call
            if gap < MIN_INTERVAL_SECONDS:
                time.sleep(MIN_INTERVAL_SECONDS - gap)
            last_call = time.monotonic()

            if verbose:
                print(f"  fetch {competition_code} season {season} ...", end=" ", flush=True)
            matches = _fetch_season(competition_code, season)
            fetched += len(matches)
            if verbose:
                print(f"{len(matches)} matches")

            for m in matches:
                row = _match_row(m)
                if row is None:
                    rejected += 1
                    continue
                con.execute("""
                    INSERT INTO team_matches(
                        event_id, competition, home_team, away_team,
                        home_goals, away_goals, kickoff_utc, source
                    ) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        competition=excluded.competition,
                        home_team=excluded.home_team,
                        away_team=excluded.away_team,
                        home_goals=excluded.home_goals,
                        away_goals=excluded.away_goals,
                        kickoff_utc=excluded.kickoff_utc,
                        source=excluded.source
                """, row)
                inserted_or_updated += 1

    return {
        "competition": competition_code,
        "fetched": fetched,
        "written": inserted_or_updated,
        "rejected": rejected,
    }


def import_all(
    competitions: Iterable[str] = DEFAULT_COMPETITIONS,
    seasons: Iterable[int] = DEFAULT_SEASONS,
    *,
    verbose: bool = True,
) -> dict:
    totals = {"fetched": 0, "written": 0, "rejected": 0, "per_competition": []}
    for code in competitions:
        if verbose:
            print(f"[{code}]")
        r = import_competition_seasons(code, seasons, verbose=verbose)
        totals["fetched"] += r["fetched"]
        totals["written"] += r["written"]
        totals["rejected"] += r["rejected"]
        totals["per_competition"].append(r)
    return totals