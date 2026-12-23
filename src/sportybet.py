import time, requests
from . import config

class SportyBetError(RuntimeError):
    pass

class SportyBetClient:
    """Read-only adapter for SportyBet's undocumented web endpoint; not an official API."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "Current-Country": config.COUNTRY,
            "Origin": config.BASE_URL,
            "Referer": config.BASE_URL + "/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36",
        })

    def get(self, path, params):
        url = f"{config.BASE_URL}/api/{config.REGION}/{path}"
        error = None
        for attempt in range(config.MAX_RETRIES):
            try:
                r = self.session.get(url, params=params, timeout=config.TIMEOUT)
                if r.status_code in (429, 500, 502, 503, 504):
                    time.sleep(min(2 ** attempt, 12))
                    continue
                r.raise_for_status()
                data = r.json()
                if isinstance(data, dict) and data.get("bizCode") not in (None, 10000):
                    raise SportyBetError(
                        f"SportyBet bizCode={data.get('bizCode')}: {data.get('message')}"
                    )
                return data
            except SportyBetError:
                raise
            except (requests.RequestException, ValueError) as e:
                error = e
                if attempt < config.MAX_RETRIES - 1:
                    time.sleep(2 ** attempt)
        raise SportyBetError(f"Request failed: {error}")

    def upcoming(self):
        events = []
        seen = set()
        page = 0
        total_num = None
        # Absolute safety cap; well above observed behaviour.
        MAX_PAGES = 100

        while page < MAX_PAGES:
            page += 1
            payload = self.get("factsCenter/pcUpcomingEvents", {
                "sportId": config.SPORT_ID,
                "marketId": "1,18",
                "pageSize": config.PAGE_SIZE,
                "pageNum": page,
                "todayGames": "false",
                "timeline": min(config.TIMELINE_HOURS, 720),
                "_t": int(time.time() * 1000),
            })
            data = payload.get("data", {}) if isinstance(payload, dict) else {}

            if total_num is None:
                total_num = data.get("totalNum")

            batch = []
            for tour in data.get("tournaments", []) or []:
                for event in tour.get("events", []) or []:
                    event["_competition"] = (
                        tour.get("name")
                        or tour.get("categoryName")
                        or "Unknown"
                    )
                    eid = event.get("eventId") or event.get("id")
                    if eid and eid not in seen:
                        seen.add(eid)
                        batch.append(event)
            events.extend(batch)

            # True end-of-data signal: an empty page.
            if not batch:
                break

            # Don't burn requests if the API stopped growing the total.
            if total_num is not None and len(events) >= int(total_num):
                break

            time.sleep(config.REQUEST_DELAY)

        # Sanity warning: silent undershoot is the only pagination bug
        # we cannot recover from. Make it loud.
        if total_num is not None and len(events) < int(total_num) - 50:
            print(
                f"[sportybet] WARNING: fetched {len(events)} < totalNum {total_num} "
                f"(possible pagination gap or endpoint change)"
            )

        return events