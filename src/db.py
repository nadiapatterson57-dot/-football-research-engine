import sqlite3
from pathlib import Path
from .config import DATABASE_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS fixtures(event_id TEXT PRIMARY KEY,competition TEXT,home_team TEXT,away_team TEXT,kickoff_utc TEXT,status TEXT,raw_json TEXT,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS odds(id INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT,market TEXT,selection TEXT,odds REAL,captured_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS team_matches(id INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT UNIQUE,competition TEXT,home_team TEXT,away_team TEXT,home_goals INTEGER,away_goals INTEGER,kickoff_utc TEXT,source TEXT DEFAULT 'imported');
CREATE TABLE IF NOT EXISTS predictions(id INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT,market TEXT,selection TEXT,probability REAL,fair_odds REAL,model_version TEXT,explanation TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,UNIQUE(event_id,market,selection,model_version));
CREATE TABLE IF NOT EXISTS acca_runs(id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,legs INTEGER,combined_odds REAL,estimated_joint_probability REAL,report_json TEXT);
"""


def _migrate(con):
    """
    Idempotent, additive migrations. Safe to run on every connect().
    Never drops or alters existing columns; only adds indexes/constraints
    that are required for upsert semantics.
    """
    # Required for ON CONFLICT(event_id, market, selection) DO UPDATE.
    # SQLite cannot add a UNIQUE *constraint* to an existing table,
    # but a UNIQUE *index* serves the same purpose for ON CONFLICT.
    con.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS
        ux_odds_event_market_selection
        ON odds(event_id, market, selection)
    """)


def connect():
    Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DATABASE_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    _migrate(con)
    return con