from collections import Counter
from datetime import datetime, timedelta, timezone

from src.sportybet import SportyBetClient
from src.normalize import normalize
from src import config

events = SportyBetClient().upcoming()

now = datetime.now(timezone.utc)
lo = now + timedelta(hours=config.MIN_KICKOFF_HOURS)
hi = now + timedelta(days=config.MAX_KICKOFF_DAYS)

reasons = Counter()
statuses = Counter()
competitions = Counter()
samples = {}

for raw in events:
    x = normalize(raw)

    status = str(x["status"])
    statuses[status] += 1
    competitions[x["competition"]] += 1

    if not all((x["event_id"], x["home"], x["away"], x["kickoff"])):
        reason = "MISSING_REQUIRED_FIELDS"

    else:
        start = datetime.fromisoformat(x["kickoff"])

        if start < lo:
            reason = "BEFORE_ALLOWED_WINDOW"
        elif start > hi:
            reason = "AFTER_ALLOWED_WINDOW"
        elif status not in (
            "NOT_STARTED", "NOT_STARTED_YET",
            "PREMATCH", "0", "None"
        ):
            reason = "UNRECOGNIZED_STATUS"
        else:
            reason = "WOULD_BE_SAVED"

    reasons[reason] += 1

    if reason != "WOULD_BE_SAVED" and reason not in samples:
        samples[reason] = {
            "event_id": x["event_id"],
            "home": x["home"],
            "away": x["away"],
            "kickoff": x["kickoff"],
            "status": x["status"],
            "competition": x["competition"],
            "raw_keys": list(raw.keys())
        }

print("\n========== COLLECTION DIAGNOSTIC ==========")
print("Total events fetched:", len(events))
print("Allowed kickoff from:", lo.isoformat())
print("Allowed kickoff until:", hi.isoformat())

print("\n--- FILTER RESULTS ---")
for reason, count in reasons.most_common():
    print(f"{reason}: {count}")

print("\n--- EVENT STATUSES ---")
for status, count in statuses.most_common():
    print(f"{status}: {count}")

print("\n--- COMPETITIONS (TOP 30) ---")
for name, count in competitions.most_common(30):
    print(f"{name}: {count}")

print("\n--- EXAMPLES OF REJECTED EVENTS ---")
for reason, sample in samples.items():
    print(f"\n{reason}:")
    for key, value in sample.items():
        print(f"  {key}: {value}")

print("\n========== END DIAGNOSTIC ==========")