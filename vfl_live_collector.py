
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright

URL = (
    "https://www.sportybet.com/ng/m/sport/"
    "vFootball/today/?marketId=18&sort=0"
)

OUTPUT = Path("data/vfl_snapshots")
OUTPUT.mkdir(parents=True, exist_ok=True)


def collect():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        try:
            page = browser.new_page()
            page.goto(URL, timeout=60000,
                      wait_until="domcontentloaded")

            print("\nVFOOTBALL DATA COLLECTOR")
            print("Select O/U and the 1.5 goal line.")
            print("Scroll through the upcoming fixtures.")
            input("Press ENTER here when ready: ")

            captured = datetime.now(timezone.utc)

            cards = page.locator(
                ".m-event-sport.m-sports-row"
            ).all_inner_texts()

            observations = []
            seen = set()

            for card in cards:
                fields = [
                    x.strip()
                    for x in card.splitlines()
                    if x.strip()
                ]

                for i, field in enumerate(fields):
                    if not re.fullmatch(r"ID \d+", field):
                        continue

                    if i < 1 or len(fields) <= i + 6:
                        continue

                    kickoff = fields[i - 1]
                    league = fields[i + 1]
                    home = fields[i + 2]
                    away = fields[i + 3]
                    line = fields[i + 4]

                    if line != "1.5":
                        continue

                    if "Virtual" not in league:
                        continue

                    if not re.fullmatch(r"\d{2}:\d{2}", kickoff):
                        continue

                    try:
                        over = float(fields[i + 5])
                        under = float(fields[i + 6])
                    except ValueError:
                        continue

                    if not (1 < over < 100 and 1 < under < 100):
                        continue

                    match_id = field.replace("ID ", "")
                    key = (league, kickoff, match_id, home, away)

                    if key in seen:
                        continue

                    seen.add(key)

                    observations.append({
                        "display_id": match_id,
                        "league": league,
                        "home": home,
                        "away": away,
                        "time_displayed": kickoff,
                        "line": 1.5,
                        "over_odds": over,
                        "under_odds": under,
                    })

            payload = {
                "source": page.url,
                "captured_at_utc": captured.isoformat(),
                "scope": "VFootball Over/Under 1.5",
                "observations": observations,
            }

            filename = OUTPUT / (
                "vfl_raw_"
                + captured.strftime("%Y%m%d_%H%M%S_%f")
                + ".json"
            )

            filename.write_text(
                json.dumps(payload, indent=2),
                encoding="utf-8"
            )

            print("\n" + "=" * 55)
            print("VFOOTBALL COLLECTION REPORT")
            print("=" * 55)
            print("Match cards found:", len(cards))
            print("Valid observations:", len(observations))

            for league in sorted({
                r["league"] for r in observations
            }):
                count = sum(
                    r["league"] == league
                    for r in observations
                )
                print(f"{league}: {count}")

            print("Saved to:", filename)

            if not observations:
                print("WARNING: No valid market data captured.")

        finally:
            browser.close()


if __name__ == "__main__":
    collect()