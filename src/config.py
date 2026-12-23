import os
from dotenv import load_dotenv
load_dotenv()

# ---------------------------------------------------------------
# SportyBet API
# ---------------------------------------------------------------
BASE_URL = os.getenv("SPORTYBET_BASE_URL", "https://www.sportybet.com").rstrip("/")
REGION = os.getenv("SPORTYBET_REGION", "ng")
COUNTRY = os.getenv("SPORTYBET_COUNTRY", "NG")
SPORT_ID = os.getenv("SPORTYBET_SPORT_ID", "sr:sport:1")
PAGE_SIZE = int(os.getenv("SPORTYBET_PAGE_SIZE", "100"))
TIMELINE_HOURS = int(os.getenv("SPORTYBET_TIMELINE_HOURS", "168"))
TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "20"))
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY_SECONDS", "0.5"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))

# ---------------------------------------------------------------
# Kickoff window (used by collector)
# ---------------------------------------------------------------
MIN_KICKOFF_HOURS = float(os.getenv("MIN_KICKOFF_HOURS", "2"))
MAX_KICKOFF_DAYS = int(os.getenv("MAX_KICKOFF_DAYS", "7"))

# ---------------------------------------------------------------
# Selection-layer constraints (do NOT affect the calibrated model)
# ---------------------------------------------------------------
# Minimum per-leg probability required to enter any slip.
MIN_SELECTION_PROBABILITY = float(os.getenv("MIN_SELECTION_PROBABILITY", "0.60"))

# Global cap on legs per slip (applies to acca, longshot, core).
MAX_ACCA_LEGS = int(os.getenv("MAX_ACCA_LEGS", "15"))

# Max legs from the same fixture (e.g. one match outcome + one goals market).
MAX_LEGS_PER_FIXTURE = int(os.getenv("MAX_LEGS_PER_FIXTURE", "2"))

# Max legs from the same competition per slip. Set to 1 to enforce full
# independence-by-league (recommended to reduce correlated variance).
# Set to 0 or a negative number to disable the cap entirely.
MAX_LEGS_PER_COMPETITION = int(os.getenv("MAX_LEGS_PER_COMPETITION", "1"))

# ---------------------------------------------------------------
# Storage
# ---------------------------------------------------------------
DATABASE_PATH = os.getenv("DATABASE_PATH", "data/real_football.db")