from datetime import datetime, timedelta, timezone

from .sportybet import SportyBetClient
from .normalize import normalize, odds_rows
from .db import connect
from . import config


def local_day_window_utc(day_offset):
    """
    Return (lo_utc, hi_utc) as tz-aware datetimes for the given day offset,
    anchored to the user's LOCAL timezone (e.g. Africa/Lagos = UTC+1).
    day_offset: None -> config window; 0 -> today; 1 -> tomorrow; N -> day N.
    """
    now_local = datetime.now().astimezone()
    if day_offset is None:
        lo_local = now_local + timedelta(hours=config.MIN_KICKOFF_HOURS)
        hi_local = now_local + timedelta(days=config.MAX_KICKOFF_DAYS)
    else:
        target = (now_local + timedelta(days=day_offset)).date()
        lo_local = datetime(target.year, target.month, target.day,
                            tzinfo=now_local.tzinfo)
        hi_local = lo_local + timedelta(days=1)
    return lo_local.astimezone(timezone.utc), hi_local.astimezone(timezone.utc)


def _ensure_predictions_log(con):
    con.execute("""
        CREATE TABLE IF NOT EXISTS predictions_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL,
            market TEXT NOT NULL,
            selection TEXT NOT NULL,
            predicted_prob REAL NOT NULL,
            odds REAL,
            competition TEXT,
            home_team TEXT,
            away_team TEXT,
            kickoff_utc TEXT,
            slip_kind TEXT,
            result TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    con.execute("""
        CREATE INDEX IF NOT EXISTS idx_predictions_log_event
        ON predictions_log(event_id)
    """)
    con.execute("""
        CREATE INDEX IF NOT EXISTS idx_predictions_log_result
        ON predictions_log(result)
    """)


def _purge_expired_fixtures(con, grace_minutes=180):
    """
    Delete fixtures whose kickoff is more than `grace_minutes` in the past.

    The collector only ever UPSERTs; without this purge, `fixtures` grows
    unbounded and stale past matches keep flowing into analyse(), diluting
    the day-filter and starving longshot candidates. This is the root fix
    for the "count: 1 candidate" symptom.

    `grace_minutes` keeps a fixture visible while the match is in progress
    so the status transition is graceful, but nothing older survives.
    """
    cutoff = (datetime.now(timezone.utc)
              - timedelta(minutes=grace_minutes)).isoformat()
    # Delete dependent odds first (no FK declared, so do it explicitly)
    con.execute("""
        DELETE FROM odds
        WHERE event_id IN (
            SELECT event_id FROM fixtures WHERE kickoff_utc < ?
        )
    """, (cutoff,))
    n = con.execute("""
        DELETE FROM fixtures WHERE kickoff_utc < ?
    """, (cutoff,)).rowcount
    return n


def log_predictions(con, legs, slip_kind):
    if not legs:
        return 0
    _ensure_predictions_log(con)
    n = 0
    for leg in legs:
        # strict kickoff lookup: the fixture table is the authority
        row = con.execute("SELECT kickoff_utc FROM fixtures WHERE event_id=?",
                          (leg.get("event_id"),)).fetchone()
        kickoff = row[0] if row else None
        con.execute("""
            INSERT INTO predictions_log(
                event_id, market, selection, predicted_prob, odds,
                competition, home_team, away_team, kickoff_utc,
                slip_kind, result
            ) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)
        """, (
            leg.get("event_id"),
            leg.get("market"),
            leg.get("selection"),
            leg.get("probability"),
            leg.get("odds"),
            leg.get("competition"),
            leg.get("home_team"),
            leg.get("away_team"),
            kickoff,
            slip_kind,
        ))
        n += 1
    return n


def collect(day_offset=None):
    """Collect upcoming fixtures and odds (local-day anchored)."""
    events = SportyBetClient().upcoming()
    # fixture lifecycle v1
    if not isinstance(events, (list, tuple)) or not events or any(not isinstance(raw, dict) for raw in events):
        raise RuntimeError("Empty or malformed provider response; collection aborted")
    lo, hi = local_day_window_utc(day_offset)
    now_utc = datetime.now(timezone.utc)
    accepted_ids = set()
    seen_ids = set()
    stale = 0

    saved = 0
    skipped_status = skipped_window = skipped_bad = 0
    odds_upserts = odds_skipped_empty = 0
    purged = 0

    with connect() as con:
        _ensure_predictions_log(con)
        purged = _purge_expired_fixtures(con)

        for raw in events:
            x = normalize(raw)

            if not all((x["event_id"], x["home"], x["away"], x["kickoff"])):
                skipped_bad += 1
                continue

            if x["event_id"] in seen_ids:
                raise RuntimeError("Duplicate provider event ID; collection aborted")
            seen_ids.add(x["event_id"])
            if not x["is_prematch"]:
                skipped_status += 1
                stale += con.execute(
                    "UPDATE fixtures SET status='stale' WHERE event_id=? AND status='not start'",
                    (x["event_id"],)).rowcount
                continue

            start = datetime.fromisoformat(x["kickoff"])
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if not (max(lo, now_utc) <= start < hi):
                skipped_window += 1
                continue

            con.execute("""
                INSERT INTO fixtures(
                    event_id, competition, home_team,
                    away_team, kickoff_utc, status,
                    raw_json, updated_at
                )
                VALUES(?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(event_id) DO UPDATE SET
                    competition=excluded.competition,
                    home_team=excluded.home_team,
                    away_team=excluded.away_team,
                    kickoff_utc=excluded.kickoff_utc,
                    status=excluded.status,
                    raw_json=excluded.raw_json,
                    updated_at=CURRENT_TIMESTAMP
            """, (
                x["event_id"],
                x["competition"],
                x["home"],
                x["away"],
                x["kickoff"],
                x["status"],
                x["raw"],
            ))

            new_rows = odds_rows(x["event_id"], x["markets"])
            # Replace accepted fixture odds atomically, not just upsert present outcomes.
            con.execute("DELETE FROM odds WHERE event_id=?", (x["event_id"],))
            if not new_rows:
                odds_skipped_empty += 1
            else:
                con.executemany("""
                    INSERT INTO odds(event_id, market, selection, odds, captured_at)
                    VALUES(?,?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT(event_id, market, selection) DO UPDATE SET
                        odds=excluded.odds,
                        captured_at=CURRENT_TIMESTAMP
                """, new_rows)
                odds_upserts += len(new_rows)

            saved += 1
            accepted_ids.add(x["event_id"])

        if not seen_ids:
            raise RuntimeError("No usable provider events; collection aborted")
        # Quarantine missing in-scope events; preserve other days and old snapshots.
        rows = con.execute("""
            SELECT event_id FROM fixtures WHERE status='not start' AND (
                julianday(kickoff_utc) IS NULL OR
                julianday(kickoff_utc)<=julianday(?) OR
                (julianday(kickoff_utc)>=julianday(?) AND julianday(kickoff_utc)<julianday(?)))
        """, (now_utc.isoformat(), lo.isoformat(), hi.isoformat())).fetchall()
        for (event_id,) in rows:
            if event_id not in accepted_ids:
                stale += con.execute(
                    "UPDATE fixtures SET status='stale' WHERE event_id=? AND status='not start'",
                    (event_id,)).rowcount

    skipped = skipped_status + skipped_window + skipped_bad
    return {
        "fetched": len(events),
        "saved": saved,
        "skipped": skipped,
        "skipped_status": skipped_status,
        "skipped_window": skipped_window,
        "skipped_bad": skipped_bad,
        "odds_upserts": odds_upserts,
        "odds_skipped_empty": odds_skipped_empty,
        "purged": purged,
        "stale": stale,
        "window_lo": lo.isoformat(),
        "window_hi": hi.isoformat(),
    }