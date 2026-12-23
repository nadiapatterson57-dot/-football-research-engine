import os
import re
import sys
import time
import asyncio
import subprocess
from datetime import datetime, timedelta
from dotenv import load_dotenv

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

if not BOT_TOKEN:
    print("ERROR: TELEGRAM_BOT_TOKEN must be set in .env")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Caching Layer (Prevents SportyBet Rate-Limits)
# ---------------------------------------------------------------------------
# Format: { day_offset: (timestamp, formatted_message) }
_CACHE = {}
CACHE_TTL_SECONDS = 300  # Cache results for 5 minutes

def _get_cache(day_offset):
    if day_offset in _CACHE:
        ts, msg = _CACHE[day_offset]
        if time.time() - ts < CACHE_TTL_SECONDS:
            return msg
    return None

def _set_cache(day_offset, msg):
    _CACHE[day_offset] = (time.time(), msg)


# ---------------------------------------------------------------------------
# CLI Execution Helpers
# ---------------------------------------------------------------------------
def _run_cli(args):
    """Run one CLI command synchronously (used inside an async thread)."""
    python_exe = sys.executable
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
            timeout=180, # 3-minute timeout per command
            cwd=os.getcwd(),
            env=env,
        )
        return result.stdout or ""
    except Exception as e:
        print(f"CLI Error {' '.join(args)}: {e}")
        return ""

def _generate_codes_for_day(day_offset):
    """Runs the pipeline for a specific day and parses the result."""
    cached = _get_cache(day_offset)
    if cached:
        return cached

    # 1. Collect fixtures for this day
    _run_cli(["collect-fixtures", "--day", str(day_offset)])

    # 2. Run the three booking commands
    # We capture the output to find the booking codes
    acca_out = _run_cli(["book-acca", "--day", str(day_offset)])
    core_out = _run_cli(["book-core", "--day", str(day_offset)])
    ls_out = _run_cli(["book-longshot", "--day", str(day_offset)])

    # 3. Parse codes
    def extract_code(text):
        m = re.search(r'shareCode=([A-Z0-9]+)', text or "")
        return m.group(1) if m else None

    acca_code = extract_code(acca_out)
    core_code = extract_code(core_out)
    ls_code = extract_code(ls_out)

    # 4. Format message
    target_date = (datetime.now() + timedelta(days=day_offset)).strftime("%A, %d %B")
    msg_lines = [f"<b>📅 {target_date}</b>"]
    
    if acca_code:
        msg_lines.append(f"📊 Over 1.5: <code>{acca_code}</code>")
    if core_code:
        msg_lines.append(f"🎯 Core: <code>{core_code}</code>")
    if ls_code:
        msg_lines.append(f"🎰 Longshot: <code>{ls_code}</code>")

    if len(msg_lines) == 1:
        msg_lines.append("<i>No qualifying fixtures for this day.</i>")

    final_msg = "\n".join(msg_lines)
    _set_cache(day_offset, final_msg)
    return final_msg

# ---------------------------------------------------------------------------
# Telegram Handlers
# ---------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends a welcome message and the main menu."""
    keyboard = [
        [InlineKeyboardButton("📅 Tomorrow's Codes", callback_data="day_1")],
        [InlineKeyboardButton("📅 Weekend (Days 5 & 6)", callback_data="day_5"), InlineKeyboardButton("📅 Day 6", callback_data="day_6")],
        [InlineKeyboardButton("❓ Help", callback_data="help")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    welcome_text = (
        f"👋 Hello {update.effective_user.first_name}!\n\n"
        "I am the SportyBet ACCA Engine. I can generate strict, data-driven booking codes for you on demand.\n\n"
        "Please select a day below:"
    )
    
    await update.message.reply_text(welcome_text, reply_markup=reply_markup, parse_mode="HTML")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles button clicks."""
    query = update.callback_query
    await query.answer() # Stop loading spinner
    
    choice = query.data
    
    if choice == "help":
        help_text = (
            "<b>How it works:</b>\n"
            "1. Select a day.\n"
            "2. The bot runs a Poisson model on historical data.\n"
            "3. It returns a SportyBet Booking Code.\n"
            "4. Click 'Load on SportyBet' to place the bet.\n\n"
            "⚠️ <i>Please bet responsibly.</i>"
        )
        await query.edit_message_text(help_text, parse_mode="HTML")
        return

    if choice.startswith("day_"):
        day_offset = int(choice.split("_")[1])
        
        # Show loading state
        await query.edit_message_text(f"⏳ Generating codes for day +{day_offset}... Please wait.")
        
        # Run the heavy CLI logic in a separate thread so it doesn't block the bot
        loop = asyncio.get_running_loop()
        result_text = await loop.run_in_executor(None, _generate_codes_for_day, day_offset)
        
        # Append a back button
        keyboard = [[InlineKeyboardButton("🔙 Back to Menu", callback_data="menu")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            text=result_text,
            reply_markup=reply_markup,
            parse_mode="HTML"
        )

    elif choice == "menu":
        # Re-show the start menu
        keyboard = [
            [InlineKeyboardButton("📅 Tomorrow's Codes", callback_data="day_1")],
            [InlineKeyboardButton("📅 Weekend (Days 5 & 6)", callback_data="day_5"), InlineKeyboardButton("📅 Day 6", callback_data="day_6")],
            [InlineKeyboardButton("❓ Help", callback_data="help")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_text("Please select a day below:", reply_markup=reply_markup)


def main():
    print("Starting Interactive Bot...")
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button_handler))

    print("Bot is polling for messages...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()