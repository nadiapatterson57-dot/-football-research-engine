"""
Football-Data.co.uk CSV importer.

Design:
  * Reads a CSV file from disk (you downloaded it). No network calls here.
  * Validates required columns: Date, HomeTeam, AwayTeam, FTHG, FTAG.
  * Skips rows missing scores or teams.
  * **Canonicalizes team names via FDCouk_TEAM_ALIASES BEFORE insert.**
    This guarantees team_matches stores the same name the model uses
    for lookup, so the model never misses a fixture due to abbreviation
    differences between the CSV source and football-data.org.
  * Upserts into team_matches with source='football-data.co.uk'.
  * event_id is derived from the RAW CSV values so re-imports are stable
    even if the alias table is extended later.
"""

import csv
from datetime import datetime

from .db import connect
from .team_aliases import resolve_fdcouk_team


DIVISION_NAMES = {
    "E0":  "Premier League",
    "E1":  "Championship",
    "E2":  "League One",
    "E3":  "League Two",
    "EC":  "National League",
    "D1":  "Bundesliga",
    "D2":  "2. Bundesliga",
    "SP1": "Primera Division",
    "SP2": "Segunda Division",
    "I1":  "Serie A",
    "I2":  "Serie B",
    "F1":  "Ligue 1",
    "F2":  "Ligue 2",
    "N1":  "Eredivisie",
    "P1":  "Primeira Liga",
    "B1":  "Jupiler Pro League",
    "T1":  "Super Lig",
    "G1":  "Super League",
    "SC0": "Premiership",
}

REQUIRED_COLUMNS = {"Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG"}


def _parse_date(raw):
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(raw.strip(), fmt).isoformat()
        except (ValueError, AttributeError):
            continue
    return None


def import_csv(path, division_code, season_label):
    competition = DIVISION_NAMES.get(division_code)
    if competition is None:
        return {
            "path": path,
            "competition": None,
            "error": f"unknown division code {division_code!r}",
            "inserted": 0, "skipped": 0,
        }

    inserted = 0
    skipped = 0

    with open(path, newline="", encoding="utf-8-sig") as f, connect() as con:
        reader = csv.DictReader(f)
        header = set(reader.fieldnames or [])
        missing = REQUIRED_COLUMNS - header
        if missing:
            return {
                "path": path,
                "competition": competition,
                "error": f"missing columns: {sorted(missing)}",
                "inserted": 0, "skipped": 0,
            }

        for row in reader:
            home_raw = (row.get("HomeTeam") or "").strip()
            away_raw = (row.get("AwayTeam") or "").strip()
            if not home_raw or not away_raw:
                skipped += 1
                continue

            try:
                hg = int(row["FTHG"])
                ag = int(row["FTAG"])
            except (KeyError, ValueError, TypeError):
                skipped += 1
                continue

            if hg < 0 or ag < 0:
                skipped += 1
                continue

            kickoff = _parse_date(row.get("Date", ""))
            if kickoff is None:
                skipped += 1
                continue

            # Canonicalize BEFORE insert — this is the fix.
            home = resolve_fdcouk_team(home_raw)
            away = resolve_fdcouk_team(away_raw)

            # event_id uses raw values so it stays stable across alias edits.
            event_id = f"fdcouk_{season_label}_{division_code}_{home_raw}_{away_raw}_{kickoff}"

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
            """, (
                event_id, competition, home, away,
                hg, ag, kickoff, "football-data.co.uk",
            ))
            inserted += 1

    return {
        "path": path,
        "competition": competition,
        "error": None,
        "inserted": inserted,
        "skipped": skipped,
    }


def import_all_csvs(pairs):
    return [import_csv(p, d, s) for p, d, s in pairs]