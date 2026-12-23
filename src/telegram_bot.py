import os
import re
import sys
import subprocess
from datetime import datetime, timezone, timedelta

import requests
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
DAY_FROM = 0
DAY_TO = 0

# --- YOUR CLOUDFLARE WORKER URL ---
CLOUDFLARE_PROXY_URL = "https://telegram-proxy-8b34.amberjewelstore238.workers.dev"

if not BOT_TOKEN or not CHAT_ID:
    print("ERROR: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env")
    sys.exit(1)


def _target_date_label(offset):
    now_local = datetime.now().astimezone()
    target = (now_local + timedelta(days=offset)).date()
    return target.strftime("%A, %d %B %Y")


def _day_word(offset):
    if offset == 0:
        return "today"
    if offset == 1:
        return "tomorrow"
    return f"day +{offset}"


def send_message(text):
    # Use the Cloudflare Worker URL instead of api.telegram.org
    url = f"{CLOUDFLARE_PROXY_URL}/bot{BOT_TOKEN}/sendMessage"
    
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    try:
        r = requests.post(url, json=payload, timeout=30)
        data = r.json()
        if not data.get("ok"):
            print(f"TELEGRAM ERROR {r.status_code}: {data}")
            return False
    except requests.RequestException as e:
        print(f"TELEGRAM REQUEST EXCEPTION: {e}")
        return False
        
    return True


def _run_cli(python_exe, args):
    try:
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        env["PYTHONIOENCODING"] = "utf-8"

        result = subprocess.run(
            [python_exe, "-m", "src.cli"] + args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            cwd=os.getcwd(),
            env=env,
        )
        if result.returncode != 0:
            print(f"WARN {' '.join(args)} rc={result.returncode}: {result.stderr[:300]}")
        return result.stdout or ""
    except subprocess.TimeoutExpired:
        print(f"TIMEOUT: {' '.join(args)}")
        return ""
    except Exception as e:
        print(f"EXC {' '.join(args)}: {e}")
        return ""


def run_pipeline_for_day(python_exe, day_offset):
    day_arg = str(day_offset)
    print(f"--- Day +{day_offset} ---")
    
    _run_cli(python_exe, ["collect-fixtures", "--day", day_arg])

    acca_json = _run_cli(python_exe, ["book-acca", "--day", day_arg, "--json"])
    core_json = _run_cli(python_exe, ["book-core", "--day", day_arg, "--json"])
    longshot_json = _run_cli(python_exe, ["book-longshot", "--day", day_arg, "--json"])

    return {
        "acca": acca_json,
        "core": core_json,
        "longshot": longshot_json
    }


def _parse_json_safe(text):
    import json
    try:
        lines = [line for line in text.splitlines() if line.startswith("{")]
        if not lines:
            return None
        return json.loads(lines[-1])
    except Exception:
        return None


def format_message(all_results, day_from, day_to):
    header_days = f"{day_from}–{day_to}" if day_from != day_to else str(day_from)
    lines = [
        "<b>⚽ SportyBet ACCA Engine</b>",
        f"<i>Multi-day slate (day +{header_days})</i>\n",
    ]

    for d in range(day_from, day_to + 1):
        day_label = _target_date_label(d)
        day_word = _day_word(d)
        lines.append(f"<b>📅 {day_label}</b> <i>({day_word})</i>")
        
        per_day = all_results.get(d, {})
        any_success = False

        # --- OVER 1.5 ACCA ---
        acca_data = _parse_json_safe(per_day.get("acca", ""))
        if acca_data and acca_data.get("legs"):
            any_success = True
            legs = acca_data["legs"]
            odds = acca_data.get("combined_odds", 0.0)
            code = acca_data.get("booking_code", "ERROR")
            
            lines.append(f"\n🟥 <b>Safe Football Ticket — {odds:.2f} Odds</b>")
            lines.append(f"📋 Code: <code>{code}</code> — {len(legs)} games.")
            lines.append("📊 <b>Top Picks</b>")
            
            for i, leg in enumerate(legs[:2], 1):
                reason = leg.get('reason', f"Model probability: {leg['probability']*100:.1f}%")
                lines.append(
                    f"\n<b>{i}. {leg['home_team']} vs {leg['away_team']}</b>\n"
                    f"{leg['competition']}\n"
                    f"🎯 <b>Over 1.5 Goals @{leg['odds']}</b>\n"
                    f"<i>BANKER — {reason}</i>"
                )
            
            if len(legs) > 2:
                lines.append(f"\n<i>...and {len(legs)-2} more games in the slip.</i>")
            
            lines.append(f'└ <a href="http://www.sportybet.com/ng/?shareCode={code}">Load Slip on SportyBet</a>')

        # --- CORE ACCA ---
        core_data = _parse_json_safe(per_day.get("core", ""))
        if core_data and core_data.get("legs"):
            any_success = True
            legs = core_data["legs"]
            odds = core_data.get("combined_odds", 0.0)
            code = core_data.get("booking_code", "ERROR")
            
            lines.append(f"\n🎯 <b>Core Straight-Win — {odds:.2f} Odds</b>")
            lines.append(f"📋 Code: <code>{code}</code> — {len(legs)} games.")
            lines.append(f'└ <a href="http://www.sportybet.com/ng/?shareCode={code}">Load Slip</a>')

        # --- LONGSHOT ACCA ---
        ls_data = _parse_json_safe(per_day.get("longshot", ""))
        if ls_data and ls_data.get("legs"):
            any_success = True
            legs = ls_data["legs"]
            odds = ls_data.get("combined_odds", 0.0)
            code = ls_data.get("booking_code", "ERROR")
            
            lines.append(f"\n🎰 <b>Longshot Lottery — {odds:.1f} Odds</b>")
            lines.append(f"📋 Code: <code>{code}</code> — {len(legs)} games.")
            lines.append(f'└ <a href="http://www.sportybet.com/ng/?shareCode={code}">Load Slip</a>')

        if not any_success:
            lines.append("  <i>No qualifying fixtures</i>")

        lines.append("") 

    lines.append("⚠️ <b>Disclaimer:</b> <i>Bet responsibly. Longshot is high-risk.</i>")
    return "\n".join(lines)


def main():
    print(f"Bot starting (day range: +{DAY_FROM} to +{DAY_TO})...")

    # Use the Cloudflare Worker URL for the auth check
    me_url = f"{CLOUDFLARE_PROXY_URL}/bot{BOT_TOKEN}/getMe"
    try:
        r = requests.get(me_url, timeout=15)
        if not r.json().get("ok"):
            print("Invalid bot token.")
            sys.exit(1)
        print(f"Authenticated as: @{r.json()['result']['username']}")
    except Exception as e:
        print(f"Network error: {e}")
        sys.exit(1)

    python_exe = sys.executable
    all_results = {}

    for d in range(DAY_FROM, DAY_TO + 1):
        all_results[d] = run_pipeline_for_day(python_exe, d)

    message = format_message(all_results, DAY_FROM, DAY_TO)

    print("\n--- MESSAGE TO SEND ---")
    print(message)
    print(f"--- END MESSAGE (length: {len(message)} chars) ---\n")

    if send_message(message):
        print("Message sent successfully.")
    else:
        print("Failed to send message.")
        sys.exit(1)


if __name__ == "__main__":
    main()