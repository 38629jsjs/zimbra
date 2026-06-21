"""
Single-account Zimbra -> Telegram mail forwarder.

What this does:
- Logs into ONE Zimbra webmail account (yours), using credentials from
  environment variables (never typed into the bot, never stored in a DB).
- Polls the inbox at a safe interval (default 7s) for new messages.
- Forwards new message subject/sender/snippet to YOUR Telegram chat.
- Auto re-logs in if the Zimbra session drops.

What this deliberately does NOT do:
- It does not accept other people's credentials.
- It does not store credentials anywhere except the process environment.
- It does not delete/purge mail.
- It does not let you "test" arbitrary mailboxes.

If a friend wants this too, they deploy their OWN copy of this repo with
their OWN environment variables and their OWN Telegram bot/chat. Nothing
in this code is multi-tenant.

------------------------------------------------------------------------
IMPORTANT: SELECTOR CUSTOMIZATION REQUIRED
------------------------------------------------------------------------
I don't have access to the real DOM of access.stockgamer.id, so the CSS
selectors below are best-guess defaults for a typical Zimbra web client.
They will probably need adjusting. Use the /debug command (sends a
screenshot + the raw HTML of the message-list container to your Telegram
chat) to find the right selectors, then update the constants in the
"SELECTORS" section below.
------------------------------------------------------------------------
"""

import asyncio
import hashlib
import logging
import os
import sys
from dataclasses import dataclass, field

from playwright.async_api import async_playwright, Page, BrowserContext, TimeoutError as PWTimeout
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ----------------------------------------------------------------------
# CONFIG (from environment variables — set these in Koyeb, not in code)
# ----------------------------------------------------------------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
TELEGRAM_CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"])
ZIMBRA_URL = os.environ.get("ZIMBRA_URL", "https://access.stockgamer.id")
ZIMBRA_USER = os.environ["ZIMBRA_USER"]      # e.g. 8jrkzlusqq@stockgamer.id
ZIMBRA_PASS = os.environ["ZIMBRA_PASS"]
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "7"))  # safe default, not 0.25s

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("zimbra-bot")

# ----------------------------------------------------------------------
# SELECTORS — adjust these after running /debug against your real site
# ----------------------------------------------------------------------
SEL_USERNAME_INPUT = 'input[name="username"]'
SEL_PASSWORD_INPUT = 'input[name="password"]'
SEL_LOGIN_BUTTON = '#loginButton'

# Selector for the container that holds the message list (used by /debug
# to dump HTML, and by the poller to find rows).
SEL_MESSAGE_LIST_CONTAINER = '.ZmMailMsgListView, .msgList, #zl__MSG'

# Selector for each individual message row within the list.
SEL_MESSAGE_ROW = '.ZmMailMsgListView-row, tr[id*="zli__"]'

# Within a row, selectors for sender / subject / snippet (relative to row).
SEL_ROW_SENDER = '.fromCell, .ZmMailMsgListView-from, [class*="from"]'
SEL_ROW_SUBJECT = '.subjCell, .ZmMailMsgListView-subject, [class*="subj"]'
SEL_ROW_SNIPPET = '.fragCell, .ZmMailMsgListView-fragment, [class*="frag"]'

# A stable-ish unique id for a row, if the site provides one in an attribute.
SEL_ROW_ID_ATTR = "id"


# ----------------------------------------------------------------------
# STATE
# ----------------------------------------------------------------------
@dataclass
class BotState:
    monitoring: bool = False
    playwright = None
    browser = None
    context: BrowserContext | None = None
    page: Page | None = None
    seen_ids: set = field(default_factory=set)
    monitor_task: asyncio.Task | None = None
    app: "Application" = None


state = BotState()


# ----------------------------------------------------------------------
# BROWSER / ZIMBRA HELPERS
# ----------------------------------------------------------------------
async def ensure_browser():
    if state.playwright is None:
        state.playwright = await async_playwright().start()
    if state.browser is None:
        state.browser = await state.playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
    if state.context is None:
        state.context = await state.browser.new_context()
    if state.page is None:
        state.page = await state.context.new_page()


async def login() -> bool:
    """Logs into Zimbra. Returns True on apparent success."""
    await ensure_browser()
    page = state.page
    try:
        await page.goto(ZIMBRA_URL, wait_until="domcontentloaded", timeout=20000)
        await page.fill(SEL_USERNAME_INPUT, ZIMBRA_USER, timeout=10000)
        await page.fill(SEL_PASSWORD_INPUT, ZIMBRA_PASS, timeout=10000)
        await page.click(SEL_LOGIN_BUTTON, timeout=10000)
        # Wait for the inbox/message list to show up as proof of login.
        await page.wait_for_selector(SEL_MESSAGE_LIST_CONTAINER, timeout=20000)
        log.info("Logged into Zimbra successfully.")
        return True
    except PWTimeout:
        log.warning("Login flow timed out — selectors may need adjusting, or site is slow.")
        return False
    except Exception as e:
        log.warning(f"Login failed: {e}")
        return False


async def is_session_alive() -> bool:
    try:
        await state.page.wait_for_selector(SEL_MESSAGE_LIST_CONTAINER, timeout=4000)
        return True
    except Exception:
        return False


def row_fingerprint(row_id: str, sender: str, subject: str) -> str:
    raw = f"{row_id}|{sender}|{subject}"
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()


async def fetch_current_rows():
    """Returns list of dicts: {id, sender, subject, snippet, fingerprint}"""
    page = state.page
    results = []
    rows = await page.query_selector_all(SEL_MESSAGE_ROW)
    for row in rows:
        try:
            row_id = (await row.get_attribute(SEL_ROW_ID_ATTR)) or ""
            sender_el = await row.query_selector(SEL_ROW_SENDER)
            subject_el = await row.query_selector(SEL_ROW_SUBJECT)
            snippet_el = await row.query_selector(SEL_ROW_SNIPPET)

            sender = (await sender_el.inner_text()).strip() if sender_el else "(unknown sender)"
            subject = (await subject_el.inner_text()).strip() if subject_el else "(no subject)"
            snippet = (await snippet_el.inner_text()).strip() if snippet_el else ""

            fp = row_fingerprint(row_id, sender, subject)
            results.append({
                "id": row_id,
                "sender": sender,
                "subject": subject,
                "snippet": snippet,
                "fingerprint": fp,
            })
        except Exception as e:
            log.debug(f"Row parse skipped: {e}")
    return results


# ----------------------------------------------------------------------
# MONITOR LOOP
# ----------------------------------------------------------------------
async def monitor_loop():
    log.info("Monitor loop starting.")
    ok = await login()
    if not ok:
        await send_to_chat("⚠️ Initial login failed. Check selectors with /debug, then /start again.")
        state.monitoring = False
        return

    # Seed seen_ids with whatever's already in the inbox so we only
    # forward NEW mail from this point forward.
    try:
        initial_rows = await fetch_current_rows()
        state.seen_ids = {r["fingerprint"] for r in initial_rows}
        log.info(f"Seeded {len(state.seen_ids)} existing messages (not forwarded).")
    except Exception as e:
        log.warning(f"Could not seed initial rows: {e}")

    while state.monitoring:
        try:
            if not await is_session_alive():
                log.info("Session appears dead — re-logging in.")
                await send_to_chat("🔄 Session dropped, reconnecting...")
                relogged = await login()
                if not relogged:
                    await asyncio.sleep(POLL_SECONDS * 2)
                    continue

            rows = await fetch_current_rows()
            new_rows = [r for r in rows if r["fingerprint"] not in state.seen_ids]

            for r in new_rows:
                state.seen_ids.add(r["fingerprint"])
                text = (
                    f"📩 *New mail*\n"
                    f"*From:* {escape_md(r['sender'])}\n"
                    f"*Subject:* {escape_md(r['subject'])}\n"
                    f"{escape_md(r['snippet'])}"
                )
                await send_to_chat(text)

        except Exception as e:
            log.warning(f"Monitor loop error: {e}")

        await asyncio.sleep(POLL_SECONDS)

    log.info("Monitor loop stopped.")


def escape_md(s: str) -> str:
    for ch in r"_*[]()~`>#+-=|{}.!":
        s = s.replace(ch, f"\\{ch}")
    return s


async def send_to_chat(text: str):
    try:
        await state.app.bot.send_message(
            chat_id=TELEGRAM_CHAT_ID, text=text, parse_mode="MarkdownV2"
        )
    except Exception:
        # Fall back to plain text if markdown escaping ever breaks.
        await state.app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text)


# ----------------------------------------------------------------------
# TELEGRAM COMMANDS
# ----------------------------------------------------------------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != TELEGRAM_CHAT_ID:
        return  # ignore anyone who isn't you
    if state.monitoring:
        await update.message.reply_text("Already monitoring your inbox.")
        return
    state.monitoring = True
    state.monitor_task = asyncio.create_task(monitor_loop())
    await update.message.reply_text(
        f"Started monitoring {ZIMBRA_USER}. I'll message you here as new mail arrives."
    )


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != TELEGRAM_CHAT_ID:
        return
    state.monitoring = False
    await update.message.reply_text("Stopped monitoring. Send /start to resume.")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != TELEGRAM_CHAT_ID:
        return
    status = "🟢 monitoring" if state.monitoring else "🔴 stopped"
    await update.message.reply_text(
        f"Status: {status}\nAccount: {ZIMBRA_USER}\nPoll interval: {POLL_SECONDS}s"
    )


async def cmd_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends a screenshot and the raw HTML of the message-list container
    so you can figure out the correct selectors for your real site."""
    if update.effective_chat.id != TELEGRAM_CHAT_ID:
        return
    await update.message.reply_text("Grabbing a screenshot + HTML snapshot...")
    try:
        await ensure_browser()
        if state.page.url == "about:blank":
            await login()

        shot_path = "/tmp/debug_screenshot.png"
        await state.page.screenshot(path=shot_path, full_page=True)
        with open(shot_path, "rb") as f:
            await context.bot.send_photo(chat_id=TELEGRAM_CHAT_ID, photo=f)

        try:
            container = await state.page.query_selector(SEL_MESSAGE_LIST_CONTAINER)
            html = await container.inner_html() if container else "(SEL_MESSAGE_LIST_CONTAINER matched nothing)"
        except Exception as e:
            html = f"(error reading container: {e})"

        html_path = "/tmp/debug_list.html"
        with open(html_path, "w") as f:
            f.write(html[:200000])  # cap size
        with open(html_path, "rb") as f:
            await context.bot.send_document(chat_id=TELEGRAM_CHAT_ID, document=f)

        await update.message.reply_text(
            "Use this to find the real class names / ids, then update the "
            "SEL_* constants at the top of bot.py and redeploy."
        )
    except Exception as e:
        await update.message.reply_text(f"Debug failed: {e}")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != TELEGRAM_CHAT_ID:
        return
    await update.message.reply_text(
        "/start - begin monitoring your inbox\n"
        "/stop - pause monitoring\n"
        "/status - show current status\n"
        "/debug - get a screenshot + HTML to fix selectors\n"
    )


# ----------------------------------------------------------------------
# ENTRY POINT
# ----------------------------------------------------------------------
def main():
    app = Application.builder().token(BOT_TOKEN).build()
    state.app = app

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("debug", cmd_debug))
    app.add_handler(CommandHandler("help", cmd_help))

    log.info("Bot starting (worker mode — no web server).")
    app.run_polling(close_loop=False)


if __name__ == "__main__":
    main()
