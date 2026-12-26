"""
Instagram Account Status Monitor — Telegram Bot
-------------------------------------------------
Monitors one or more Instagram usernames and reports:
  - current status (ACTIVE / BANNED-OR-SUSPENDED / UNKNOWN)
  - when that status started (first-seen timestamp)
  - elapsed time in that status (auto-refreshing style, like the
    screenshot, but with its own unique layout + live re-check loop)

Repeats the check every CHECK_INTERVAL_SECONDS automatically and only
pings the chat when the status actually *changes* (active -> banned,
or banned -> active again, i.e. "unban" detection), plus an optional
periodic heartbeat so you know it's still alive.

Requirements:
    pip install python-telegram-bot==21.6 requests --break-system-packages

Run:
    export BOT_TOKEN="123456:ABC-your-bot-token"
    python3 bot.py
"""

import asyncio
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# --------------------------------------------------------------------------
# Keep-alive web server (so free hosts like Replit/Glitch don't put this to
# sleep — an external pinger like UptimeRobot hits this URL every few min)
# --------------------------------------------------------------------------

class _PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"IG monitor bot is alive")

    def log_message(self, format, *args):
        pass  # keep logs quiet


def start_keep_alive_server():
    port = int(os.environ.get("PORT", 3000))
    server = ThreadingHTTPServer(("0.0.0.0", port), _PingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9066376340:AAFrfYGfCWDA7SfwdFv2X7ih8vxLP7O8-Gs")
DATA_FILE = os.path.join(os.path.dirname(__file__), "monitor_state.json")

CHECK_INTERVAL_SECONDS = 60          # how often background loop checks all accounts (every 1 min)
HEARTBEAT_EVERY_N_CHECKS = 0         # set >0 if you want periodic "still watching" pings too
REQUEST_TIMEOUT = 12

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("ig-monitor")

# --------------------------------------------------------------------------
# Status checking
# --------------------------------------------------------------------------

STATUS_ACTIVE = "ACTIVE"
STATUS_BANNED = "BANNED"      # covers suspended / disabled / not-found
STATUS_UNKNOWN = "UNKNOWN"    # network hiccup, couldn't tell this round

BANNED_MARKERS = [
    "Sorry, this page isn't available",
    "the link you followed may be broken",
    "page not found",
]


def check_instagram_status(username: str) -> str:
    """Hits the public profile page and classifies the account."""
    url = f"https://www.instagram.com/{username}/"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as e:
        log.warning("Network error checking %s: %s", username, e)
        return STATUS_UNKNOWN

    if resp.status_code == 404:
        return STATUS_BANNED

    if resp.status_code == 200:
        body = resp.text
        if any(marker.lower() in body.lower() for marker in BANNED_MARKERS):
            return STATUS_BANNED
        # a real profile page embeds og:title / profile schema markup
        if 'property="og:title"' in body or '"ProfilePage"' in body:
            return STATUS_ACTIVE
        # ambiguous body, treat cautiously as unknown rather than guessing
        return STATUS_UNKNOWN

    # 429 / 503 etc. — Instagram throttling, not a ban signal
    return STATUS_UNKNOWN


# --------------------------------------------------------------------------
# Persistent state
# --------------------------------------------------------------------------

@dataclass
class Watch:
    username: str
    chat_id: int
    status: str = STATUS_UNKNOWN
    since_ts: float = field(default_factory=lambda: time.time())
    checks_done: int = 0

    def key(self):
        return f"{self.chat_id}:{self.username.lower()}"


class Store:
    def __init__(self, path: str):
        self.path = path
        self.watches: dict[str, Watch] = {}
        self._load()

    def _load(self):
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for k, v in raw.items():
                self.watches[k] = Watch(**v)

    def save(self):
        raw = {k: asdict(w) for k, w in self.watches.items()}
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2)

    def add(self, chat_id: int, username: str) -> Watch:
        w = Watch(username=username, chat_id=chat_id)
        self.watches[w.key()] = w
        self.save()
        return w

    def remove(self, chat_id: int, username: str) -> bool:
        key = f"{chat_id}:{username.lower()}"
        if key in self.watches:
            del self.watches[key]
            self.save()
            return True
        return False

    def list_for_chat(self, chat_id: int):
        return [w for w in self.watches.values() if w.chat_id == chat_id]


store = Store(DATA_FILE)


def fmt_elapsed(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} hour{'s' if h != 1 else ''}")
    if m or h:
        parts.append(f"{m} minute{'s' if m != 1 else ''}")
    parts.append(f"{s} second{'s' if s != 1 else ''}")
    return ", ".join(parts)


def status_emoji(status: str) -> str:
    return {STATUS_ACTIVE: "🟢", STATUS_BANNED: "🔴", STATUS_UNKNOWN: "🟡"}[status]


def render_card(w: Watch, header: str) -> str:
    elapsed = fmt_elapsed(time.time() - w.since_ts)
    since_dt = datetime.fromtimestamp(w.since_ts, tz=timezone.utc).astimezone()
    return (
        f"📡 <b>{header}</b>\n"
        f"👤 @{w.username}\n"
        f"{status_emoji(w.status)} Status: <b>{w.status}</b>\n"
        f"🕒 Since: {since_dt.strftime('%d %b %Y, %I:%M %p')}\n"
        f"⏱ Elapsed in this state: {elapsed}\n"
        f"🔁 Checks performed: {w.checks_done}"
    )


# --------------------------------------------------------------------------
# Telegram command handlers
# --------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Instagram Status Monitor bot.\n\n"
        "/monitor <username> — start tracking an account\n"
        "/unmonitor <username> — stop tracking\n"
        "/list — show everything you're tracking\n"
        "/status <username> — check one right now"
    )


async def cmd_monitor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /monitor <instagram_username>")
        return
    username = context.args[0].lstrip("@")
    chat_id = update.effective_chat.id

    msg = await update.message.reply_text(f"🔍 Checking @{username} for the first time...")
    status = await asyncio.to_thread(check_instagram_status, username)

    w = store.add(chat_id, username)
    w.status = status
    w.since_ts = time.time()
    w.checks_done = 1
    store.save()

    await msg.edit_text(render_card(w, "Now Monitoring"), parse_mode=ParseMode.HTML)


async def cmd_unmonitor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /unmonitor <instagram_username>")
        return
    username = context.args[0].lstrip("@")
    ok = store.remove(update.effective_chat.id, username)
    if ok:
        await update.message.reply_text(f"🛑 Stopped monitoring @{username}")
    else:
        await update.message.reply_text(f"@{username} wasn't being monitored here.")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    watches = store.list_for_chat(update.effective_chat.id)
    if not watches:
        await update.message.reply_text("Nothing being monitored yet. Use /monitor <username>.")
        return
    lines = [render_card(w, "Tracked Account") for w in watches]
    await update.message.reply_text("\n\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /status <instagram_username>")
        return
    username = context.args[0].lstrip("@")
    chat_id = update.effective_chat.id
    key = f"{chat_id}:{username.lower()}"
    w = store.watches.get(key)
    if not w:
        await update.message.reply_text(f"@{username} isn't tracked. Use /monitor {username} first.")
        return

    msg = await update.message.reply_text("🔍 Checking right now...")
    new_status = await asyncio.to_thread(check_instagram_status, username)
    if new_status != w.status and new_status != STATUS_UNKNOWN:
        w.status = new_status
        w.since_ts = time.time()
    w.checks_done += 1
    store.save()
    await msg.edit_text(render_card(w, "Live Status Check"), parse_mode=ParseMode.HTML)


# --------------------------------------------------------------------------
# Background monitor loop
# --------------------------------------------------------------------------

async def background_loop(app: Application):
    tick = 0
    while True:
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
        tick += 1
        for w in list(store.watches.values()):
            new_status = await asyncio.to_thread(check_instagram_status, w.username)
            w.checks_done += 1

            if new_status == STATUS_UNKNOWN:
                store.save()
                continue  # don't flip state on a flaky/throttled check

            if new_status != w.status:
                old_status = w.status
                w.status = new_status
                w.since_ts = time.time()
                store.save()

                # Stay silent while it's down/banned — only ping when it
                # actually comes back ACTIVE (that's the "unban" moment).
                if new_status == STATUS_ACTIVE:
                    header = (
                        "🏆 Account Unbanned / Back Active"
                        if old_status == STATUS_BANNED
                        else "✅ Account Is Active"
                    )
                    try:
                        await app.bot.send_message(
                            chat_id=w.chat_id,
                            text=render_card(w, header),
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception as e:
                        log.warning("Couldn't notify chat %s: %s", w.chat_id, e)
                # else: went to BANNED -> stay quiet, no message sent
            else:
                store.save()

        if HEARTBEAT_EVERY_N_CHECKS and tick % HEARTBEAT_EVERY_N_CHECKS == 0:
            chat_ids = {w.chat_id for w in store.watches.values()}
            for chat_id in chat_ids:
                watches = store.list_for_chat(chat_id)
                lines = [render_card(w, "Heartbeat Update") for w in watches]
                try:
                    await app.bot.send_message(
                        chat_id=chat_id,
                        text="\n\n".join(lines),
                        parse_mode=ParseMode.HTML,
                    )
                except Exception as e:
                    log.warning("Heartbeat failed for %s: %s", chat_id, e)


async def on_startup(app: Application):
    app.create_task(background_loop(app))


def main():
    if BOT_TOKEN == "PUT_YOUR_BOT_TOKEN_HERE":
        raise SystemExit("Set BOT_TOKEN env var (get one from @BotFather) before running.")

    start_keep_alive_server()

    app = Application.builder().token(BOT_TOKEN).post_init(on_startup).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("monitor", cmd_monitor))
    app.add_handler(CommandHandler("unmonitor", cmd_unmonitor))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("status", cmd_status))

    log.info("Bot starting...")
    app.run_polling()


if __name__ == "__main__":
    main()
