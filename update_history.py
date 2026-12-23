"""Stage Football-Data.co.uk history and audit overlaps; never write to SQLite."""
import csv
import io
import sqlite3
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path, PurePosixPath

import requests

ROOT = Path(__file__).resolve().parent
SEASONS = {"2526": (date(2025, 7, 1), date(2026, 6, 30)),
           "2627": (date(2026, 7, 1), date(2027, 6, 30))}
BASE = "https://football-data.co.uk/mmz4281"
REQUIRED = {"Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG"}


def parse_date(value):
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except (ValueError, AttributeError):
            pass
    return None


def decode_csv(data):
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252")


def inspect_csv(text, division, season, competition, resolve, existing):
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if not REQUIRED.issubset(reader.fieldnames or []):
        raise ValueError("missing required CSV columns")
    start, end = SEASONS[season]
    end = min(end, date.today())
    stats = Counter()
    seen = {}
    dates = []
    for row in reader:
        home = (row.get("HomeTeam") or "").strip()
        away = (row.get("AwayTeam") or "").strip()
        day = parse_date(row.get("Date") or "")
        try:
            score = (int(row["FTHG"]), int(row["FTAG"]))
        except (ValueError, TypeError, KeyError):
            stats["skipped"] += 1
            continue
        if not home or not away or min(score) < 0 or day is None:
            stats["skipped"] += 1
            continue
        if not start <= day <= end or (row.get("Div") or division).strip() != division:
            stats["out_of_scope"] += 1
            continue
        key = (competition, resolve(home), resolve(away), day.isoformat())
        if key in seen:
            stats["duplicate_csv"] += 1
            if seen[key] != score:
                stats["conflict"] += 1
            continue
        seen[key] = score
        dates.append(day)
        if key in existing:
            if existing[key] == {score}:
                stats["overlap"] += 1
            else:
                stats["conflict"] += 1
        else:
            stats["new"] += 1
    return stats, min(dates, default=None), max(dates, default=None)


def main():
    # Import the project's own alias and division mappings.
    from src.history_csv import DIVISION_NAMES
    from src.team_aliases import resolve_fdcouk_team, resolve_team

    db = ROOT / "data" / "real_football.db"
    if not db.is_file():
        raise FileNotFoundError(f"Project database not found: {db}")
    existing = defaultdict(set)
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as con:
        labels = defaultdict(list)
        for eid, comp, home, away, day, hg, ag, source in con.execute(
            "SELECT event_id, competition, home_team, away_team, "
            "substr(kickoff_utc,1,10), home_goals, away_goals, source FROM team_matches"
        ):
            existing[(comp, home, away, day)].add((hg, ag))
            if source == "football-data.co.uk" and eid:
                parts = eid.split("_", 3)
                if len(parts) >= 3:
                    labels[(parts[1], parts[2])].append(day or "")
        print("EXISTING SEASON LABELS (count, first date, last date)")
        for label, days in sorted(labels.items()):
            print(*label, len(days), min(days), max(days))

    # Do not change historical aliases during this audit. This is the same
    # canonicalisation used by the current CSV importer.
    staging = ROOT / "data" / "csv_staging"
    totals = Counter()
    failures = []
    with requests.Session() as session:
        for season in SEASONS:
            print(f"\nSEASON {season}: new / overlap / conflict / skipped / out_of_scope / duplicate_csv")
            try:
                response = session.get(f"{BASE}/{season}/data.zip", timeout=(15, 90))
                response.raise_for_status()
                archive = zipfile.ZipFile(io.BytesIO(response.content))
            except (requests.RequestException, zipfile.BadZipFile) as exc:
                failures.append(f"{season}: {exc}")
                continue
            with archive:
                members = defaultdict(list)
                for info in archive.infolist():
                    if not info.is_dir():
                        members[PurePosixPath(info.filename).name.upper()].append(info)
                for division, competition in DIVISION_NAMES.items():
                    matches = members.get(f"{division}.CSV", [])
                    if len(matches) != 1:
                        failures.append(f"{season}/{division}: missing or ambiguous CSV")
                        continue
                    try:
                        info = matches[0]
                        if info.file_size > 10_000_000:
                            raise ValueError("unexpectedly large CSV")
                        text = decode_csv(archive.read(info))
                        stats, first, last = inspect_csv(
                            text, division, season, competition, resolve_fdcouk_team, existing
                        )
                        if first is None:
                            raise ValueError("no valid completed matches in requested season")
                        target = staging / season / f"{division}.csv"
                        target.parent.mkdir(parents=True, exist_ok=True)
                        temp = target.with_suffix(".tmp")
                        temp.write_text(text, encoding="utf-8", newline="")
                        temp.replace(target)
                        totals.update(stats)
                        totals["files"] += 1
                        print(f"{division:4} {stats['new']:4} / {stats['overlap']:4} / "
                              f"{stats['conflict']:3} / {stats['skipped']:3} / "
                              f"{stats['out_of_scope']:3} / {stats['duplicate_csv']:3}"
                              f"  {first} to {last}")
                    except (ValueError, OSError, UnicodeError, zipfile.BadZipFile) as exc:
                        failures.append(f"{season}/{division}: {exc}")
    print("\nTOTALS:", dict(totals))
    if failures:
        print("UNAVAILABLE OR FAILED FILES:")
        for item in failures:
            print(" ", item)
    print("Audit only: database unchanged. Do not batch import staging files yet.")
    return 1 if failures or totals["conflict"] or totals["out_of_scope"] or totals["duplicate_csv"] else 0


if __name__ == "__main__":
    sys.exit(main())
