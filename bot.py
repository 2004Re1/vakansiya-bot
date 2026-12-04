"""
Vacancy bot.

Two ways to run it:
  python bot.py            one run (used by GitHub Actions every ~5 minutes)
  python bot.py --forever  stays running and answers within seconds (used on the Azure VM)

Each run (or each loop in --forever mode):
  1. loads the bot's memory (bot_data.enc),
  2. every few hours, checks the job sites,
  3. answers the messages users sent,
  4. after a site check, sends new vacancies to users who have notifications on,
  5. saves the memory.

Everything the bot shows in Telegram is in Azerbaijani.
"""

import asyncio
import hashlib
import html
import logging
import sys
from datetime import datetime, timedelta

from telegram import Bot, BotCommand, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import (Conflict, Forbidden, InvalidToken, NetworkError, RetryAfter,
                            TelegramError)

import config
import scrapers
import storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx (used by python-telegram-bot) logs every request URL, and those URLs contain the token.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

# Commands shown in Telegram's "/" menu (name, Azerbaijani description).
COMMANDS = [
    ("start", "Botu başlat və vakansiyaları göstər"),
    ("yeni", "Yalnız görmədiyiniz vakansiyalar"),
    ("axtar", "Açar sözlə axtarış, məs: /axtar python"),
    ("saytlar", "Saytların vəziyyəti və son yoxlama"),
    ("dayandir", "Avtomatik bildirişləri dayandır"),
    ("davam", "Avtomatik bildirişləri yenidən aç"),
    ("komek", "Kömək və əmrlərin siyahısı"),
]

SHORT_DESCRIPTION = "Azərbaycan iş saytlarından son İT vakansiyaları"
DESCRIPTION = (
    "Bu bot Azərbaycanın iş saytlarından son 14 gündə dərc olunmuş İT vakansiyalarını "
    "toplayır və yeni elanları sizə göndərir. Başlamaq üçün /start yazın."
)

HELP_TEXT = (
    "ℹ️ <b>Əmrlər</b>\n"
    "/start — bütün vakansiyaları göstər\n"
    "/yeni — yalnız görmədiyiniz vakansiyalar\n"
    "/axtar söz — açar sözlə axtarış (məs: /axtar python)\n"
    "/saytlar — saytların vəziyyəti və son yoxlama vaxtı\n"
    "/dayandir — avtomatik bildirişləri dayandır\n"
    "/davam — avtomatik bildirişləri yenidən aç\n"
    "/komek — bu kömək mesajı\n\n"
    f"🆕 — hələ görmədiyiniz vakansiya\n"
    f"📅 ~ — saytda tarix yoxdur, bot elanı ilk dəfə həmin gün görüb\n"
    f"Yalnız son {config.MAX_AGE_DAYS} gündə dərc olunmuş elanlar göstərilir.\n"
    f"Saytlar təxminən hər {config.SCRAPE_EVERY_HOURS} saatdan bir yoxlanılır."
)
# Only true for the GitHub Actions version; the --forever version answers at once.
SLOW_NOTE = "\n\n⏱ Bot bir neçə dəqiqədən bir işə düşür, ona görə cavab 5–15 dəqiqə gecikə bilər."
ALWAYS_ON = False   # set to True by --forever

NO_COMPANY = "Şirkət göstərilməyib"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def now_baku():
    return datetime.now(config.BAKU_TZ)


def format_day(iso_date):
    """'2026-12-04' -> '04.12.2026'"""
    year, month, day = iso_date[:10].split("-")
    return f"{day}.{month}.{year}"


def format_moment(iso_time):
    """ISO time -> '04.12 18:05' (Baku time)"""
    if not iso_time:
        return "—"
    return datetime.fromisoformat(iso_time).astimezone(config.BAKU_TZ).strftime("%d.%m %H:%M")


def simplify(text):
    """Lowercase and turn Azerbaijani letters into plain Latin ones, so a search
    for 'muhendis' also finds 'mühəndis'."""
    text = text.replace("İ", "i").replace("I", "ı").lower()
    return text.translate(str.maketrans("əıöüğşç", "eiougsc"))


def utf16_length(text):
    # Telegram counts message length in UTF-16 units (an emoji counts as 2).
    return len(text.encode("utf-16-le")) // 2


def get_user(state, chat_id):
    return state["users"].setdefault(chat_id, {"notify": True, "seen": []})


# ---------------------------------------------------------------------------
# Building messages
# ---------------------------------------------------------------------------

def current_vacancies(state):
    """Cached vacancies from the last MAX_AGE_DAYS days, grouped by site."""
    cutoff = (now_baku().date() - timedelta(days=config.MAX_AGE_DAYS)).isoformat()
    grouped = {}
    for site in config.ENABLED_SITES:
        items = []
        for v in state["vacancies"].get(site, []):
            key = storage.vacancy_key(v)
            # Some sites may show no posting date. For those we use the day the bot
            # first saw the vacancy instead, so the 14-day rule still works.
            # Such dates are shown with "~" in front.
            shown_date = v.get("date") or state["first_seen"].get(key, {}).get("f")
            if not shown_date or shown_date < cutoff:
                continue
            items.append({**v, "key": key, "shown_date": shown_date,
                          "estimated": not v.get("date")})
        grouped[site] = items
    return grouped


def vacancy_text(v, is_new):
    """Two lines per vacancy: linked title, then company · date · salary."""
    title = f"<b>{html.escape(v['title'])}</b>"
    if v.get("url"):
        title = f'<a href="{html.escape(v["url"], quote=True)}">{title}</a>'
    details = [f"🏢 {html.escape(v.get('company') or NO_COMPANY)}",
               f"📅 {'~' if v['estimated'] else ''}{format_day(v['shown_date'])}"]
    if v.get("salary"):
        details.append(f"💰 {html.escape(v['salary'])}")
    return ("🆕 " if is_new else "") + title + "\n" + " · ".join(details)


def build_blocks(state, user, grouped, show_warnings=True):
    """Turn grouped vacancies into text blocks. A block is never split across
    two messages. Each site header is glued to its first vacancy.
    Returns (blocks, keys of the vacancies shown)."""
    seen = set(user["seen"])
    blocks, shown_keys = [], []
    for site in config.ENABLED_SITES:
        items = grouped.get(site, [])
        status = state["sites"].get(site, {})
        warning = f"⚠️ {site} hazırda əlçatan deyil" \
            if show_warnings and status and not status.get("ok") else None
        if not items:
            if warning:
                blocks.append(warning)
            continue
        # Unseen vacancies first, then newest first.
        items = sorted(items, key=lambda v: v["shown_date"], reverse=True)
        items = sorted(items, key=lambda v: v["key"] in seen)
        new_count = sum(1 for v in items if v["key"] not in seen)
        header = f"📌 <b>{site}</b> ({len(items)} vakansiya, {new_count} yeni)"
        if warning:
            header = warning + f" (son məlumat: {format_moment(status.get('last_ok'))})\n" + header
        for index, v in enumerate(items):
            text = vacancy_text(v, v["key"] not in seen)
            blocks.append(header + "\n\n" + text if index == 0 else text)
            shown_keys.append(v["key"])
    return blocks, shown_keys


def pack_messages(blocks):
    """Join blocks into messages under Telegram's limit, never cutting a block."""
    messages, current = [], ""
    for block in blocks:
        candidate = block if not current else current + "\n\n" + block
        if utf16_length(candidate) <= config.MAX_MESSAGE_LENGTH:
            current = candidate
        else:
            if current:
                messages.append(current)
            current = block
    if current:
        messages.append(current)
    return messages


def last_check_line(state):
    if not state.get("last_scrape"):
        return "🕒 Saytlar hələ yoxlanılmayıb."
    return f"🕒 Son yoxlama: {format_moment(state['last_scrape'])}"


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

async def send(bot, state, chat_id, text):
    """Send one message. Returns False if the user blocked the bot."""
    for _ in range(3):
        try:
            await bot.send_message(
                chat_id=int(chat_id), text=text, parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True))
            await asyncio.sleep(0.4)   # stay well below Telegram's rate limits
            return True
        except RetryAfter as error:   # Telegram asks us to slow down
            delay = error.retry_after
            delay = delay.total_seconds() if hasattr(delay, "total_seconds") else delay
            await asyncio.sleep(float(delay) + 1)
        except Forbidden:            # the user blocked the bot or deleted the chat
            state["users"].pop(chat_id, None)
            log.info("A user blocked the bot; removed them")
            return False
        except TelegramError as error:
            log.error("Could not send a message: %s", error)
            return True
    return True


async def send_listing(bot, state, chat_id, intro, blocks, shown_keys):
    """Send intro + blocks split into messages, then mark the vacancies as seen."""
    for message in pack_messages([intro] + blocks):
        if not await send(bot, state, chat_id, message):
            return
    user = get_user(state, chat_id)
    user["seen"] = list(dict.fromkeys(user["seen"] + shown_keys))


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

async def cmd_start(bot, state, chat_id):
    user = get_user(state, chat_id)
    grouped = current_vacancies(state)
    blocks, keys = build_blocks(state, user, grouped)
    seen = set(user["seen"])
    total = sum(len(items) for items in grouped.values())
    new = sum(1 for items in grouped.values() for v in items if v["key"] not in seen)
    intro = (f"👋 Salam! Son {config.MAX_AGE_DAYS} gündə dərc olunmuş İT vakansiyaları.\n"
             f"{last_check_line(state)}\n"
             f"📊 Cəmi: {total} vakansiya, {new} yeni\n"
             "Yalnız yeniləri görmək üçün /yeni, axtarış üçün /axtar, "
             "bütün əmrlər üçün /komek yazın.")
    if total == 0:
        intro += f"\n\nSon {config.MAX_AGE_DAYS} gündə vakansiya tapılmadı."
    await send_listing(bot, state, chat_id, intro, blocks, keys)


async def cmd_new(bot, state, chat_id):
    user = get_user(state, chat_id)
    seen = set(user["seen"])
    grouped = {site: [v for v in items if v["key"] not in seen]
               for site, items in current_vacancies(state).items()}
    blocks, keys = build_blocks(state, user, grouped)
    count = len(keys)
    intro = f"🆕 Görmədiyiniz {count} yeni vakansiya:" if count else "Yeni vakansiya yoxdur ✅"
    await send_listing(bot, state, chat_id, intro, blocks, keys)


async def cmd_search(bot, state, chat_id, query):
    query = query.strip()
    if not query:
        await send(bot, state, chat_id, "Axtarış üçün söz yazın, məsələn: /axtar python")
        return
    user = get_user(state, chat_id)
    needle = simplify(query)
    grouped = {site: [v for v in items
                      if needle in simplify(v["title"] + " " + (v.get("company") or ""))]
               for site, items in current_vacancies(state).items()}
    blocks, keys = build_blocks(state, user, grouped, show_warnings=False)
    shown = html.escape(query)
    intro = f"🔎 «{shown}» üzrə {len(keys)} nəticə:" if keys else \
        f"🔎 «{shown}» üzrə heç nə tapılmadı."
    await send_listing(bot, state, chat_id, intro, blocks, keys)


async def cmd_sites(bot, state, chat_id):
    lines = ["🌐 <b>Saytların vəziyyəti</b>"]
    grouped = current_vacancies(state)
    for site in config.ENABLED_SITES:
        status = state["sites"].get(site)
        if not status:
            lines.append(f"⏳ {site} — hələ yoxlanılmayıb")
        elif status.get("ok"):
            lines.append(f"✅ {site} — {len(grouped.get(site, []))} vakansiya · "
                         f"yoxlanılıb {format_moment(status.get('checked'))}")
        else:
            lines.append(f"⚠️ {site} — əlçatan deyil · son cəhd "
                         f"{format_moment(status.get('checked'))}")
    if state.get("last_scrape"):
        next_check = datetime.fromisoformat(state["last_scrape"]) + \
            timedelta(hours=config.SCRAPE_EVERY_HOURS)
        lines.append(f"\n🔄 Növbəti yoxlama təxminən: {format_moment(next_check.isoformat())}")
    await send(bot, state, chat_id, "\n".join(lines))


async def cmd_stop(bot, state, chat_id):
    get_user(state, chat_id)["notify"] = False
    await send(bot, state, chat_id,
               "🔕 Avtomatik bildirişlər dayandırıldı. Yenidən açmaq üçün /davam yazın.")


async def cmd_resume(bot, state, chat_id):
    get_user(state, chat_id)["notify"] = True
    await send(bot, state, chat_id,
               "🔔 Avtomatik bildirişlər aktivdir. Yeni vakansiyalar avtomatik göndəriləcək. "
               "Dayandırmaq üçün /dayandir yazın.")


async def handle_update(bot, state, update):
    message = update.message
    if not message or not message.text:
        return
    chat_id = str(message.chat_id)
    command, _, argument = message.text.strip().partition(" ")
    command = command.split("@")[0].lower()   # "/start@MyBot" -> "/start"

    if command == "/start":
        await cmd_start(bot, state, chat_id)
    elif command == "/yeni":
        await cmd_new(bot, state, chat_id)
    elif command == "/axtar":
        await cmd_search(bot, state, chat_id, argument)
    elif command == "/saytlar":
        await cmd_sites(bot, state, chat_id)
    elif command == "/dayandir":
        await cmd_stop(bot, state, chat_id)
    elif command == "/davam":
        await cmd_resume(bot, state, chat_id)
    elif command in ("/komek", "/help"):
        await send(bot, state, chat_id, HELP_TEXT + ("" if ALWAYS_ON else SLOW_NOTE))
    else:
        await send(bot, state, chat_id,
                   "Bu əmri tanımadım. Əmrlərin siyahısı üçün /komek yazın.")


# ---------------------------------------------------------------------------
# Scraping and notifications
# ---------------------------------------------------------------------------

def scrape_is_due(state):
    if not state.get("last_scrape"):
        return True
    if any(site not in state["sites"] for site in config.ENABLED_SITES):
        return True   # a site was just added
    last = datetime.fromisoformat(state["last_scrape"])
    return now_baku() - last >= timedelta(hours=config.SCRAPE_EVERY_HOURS)


def scrape(state):
    apply_scrape_results(state, scrapers.run_all(config.ENABLED_SITES))


def apply_scrape_results(state, results):
    """Store the results of a site check in the bot's memory."""
    moment = now_baku().isoformat(timespec="seconds")
    today = now_baku().date().isoformat()
    for site, result in results.items():
        status = state["sites"].setdefault(site, {})
        status["checked"] = moment
        if result["ok"]:
            state["vacancies"][site] = result["vacancies"]
            status.update(ok=True, last_ok=moment, count=len(result["vacancies"]), error=None)
            for v in result["vacancies"]:
                seen_info = state["first_seen"].setdefault(storage.vacancy_key(v), {"f": today})
                seen_info["l"] = today
        else:
            # Keep the previous list, so users still see the last known vacancies.
            status.update(ok=False, error=result["error"])
    # Forget sites that were switched off in config.py.
    for site in list(state["vacancies"]) + list(state["sites"]):
        if site not in config.ENABLED_SITES:
            state["vacancies"].pop(site, None)
            state["sites"].pop(site, None)
    state["last_scrape"] = moment


async def send_notifications(bot, state):
    sent = 0
    for chat_id, user in list(state["users"].items()):
        if not user.get("notify"):
            continue
        seen = set(user["seen"])
        grouped = {site: [v for v in items if v["key"] not in seen]
                   for site, items in current_vacancies(state).items()}
        blocks, keys = build_blocks(state, user, grouped, show_warnings=False)
        if not keys:
            continue
        intro = (f"🔔 Yeni İT vakansiyaları: {len(keys)}\n"
                 "Bildirişləri dayandırmaq üçün /dayandir yazın.")
        await send_listing(bot, state, chat_id, intro, blocks, keys)
        sent += 1
    log.info("Sent notifications to %d user(s)", sent)


def prune(state):
    """Forget vacancies not seen on any site for 30 days, to keep the file small."""
    limit = (now_baku().date() - timedelta(days=30)).isoformat()
    state["first_seen"] = {key: info for key, info in state["first_seen"].items()
                           if info.get("l", info.get("f", "")) >= limit}
    for user in state["users"].values():
        user["seen"] = [key for key in user["seen"] if key in state["first_seen"]]


# ---------------------------------------------------------------------------
# Telegram plumbing
# ---------------------------------------------------------------------------

async def register_commands(bot, state):
    """Register the "/" menu and the bot description, only when they change."""
    version = hashlib.sha1(repr((COMMANDS, SHORT_DESCRIPTION, DESCRIPTION)).encode()).hexdigest()
    if state.get("commands_version") == version:
        return
    await bot.set_my_commands([BotCommand(name, text) for name, text in COMMANDS])
    await bot.set_my_short_description(SHORT_DESCRIPTION)
    await bot.set_my_description(DESCRIPTION)
    state["commands_version"] = version
    log.info("Registered the command menu with Telegram")


async def read_updates(bot, state):
    """All messages sent to the bot since the last run."""
    updates, webhook_deleted = [], False
    while True:
        try:
            batch = await bot.get_updates(offset=state["offset"] or None, timeout=0,
                                          limit=100, allowed_updates=["message"])
        except Conflict:
            if webhook_deleted:
                raise
            # A webhook is set (e.g. from another tutorial); it blocks reading messages.
            log.warning("A webhook was set; deleting it so the bot can read messages")
            await bot.delete_webhook()
            webhook_deleted = True
            continue
        updates += batch
        if batch:
            state["offset"] = batch[-1].update_id + 1
        if len(batch) < 100:
            return updates


async def run(token):
    state = storage.load(config.DATA_FILE, token)
    before = storage.snapshot(state)
    async with Bot(token) as bot:
        updates = []
        try:
            await register_commands(bot, state)
            updates = await read_updates(bot, state)
            log.info("%d new message(s)", len(updates))

            scraped = False
            if scrape_is_due(state):
                # Scraping uses normal (blocking) requests, so run it in a thread.
                await asyncio.to_thread(scrape, state)
                scraped = True

            for update in updates:
                try:
                    await handle_update(bot, state, update)
                except Exception:
                    log.exception("Error while answering a message")

            # Commands are answered first, so a user who just sent /start
            # does not get the same vacancies again as a notification.
            if scraped:
                await send_notifications(bot, state)
            prune(state)
        finally:
            if storage.snapshot(state) != before:
                storage.save(config.DATA_FILE, token, state)
                log.info("Saved %s", config.DATA_FILE)
        if updates:
            # Tell Telegram these messages are handled, even if the commit fails later.
            await bot.get_updates(offset=state["offset"], timeout=0, limit=1)


async def run_forever(token):
    """Always-on mode for a server (the Azure VM). Uses Telegram "long polling":
    we ask Telegram for new messages and it answers the moment one arrives
    (or after 25 seconds of silence), so replies take a second or two.
    Site checks run in the background, so the bot keeps answering meanwhile."""
    global ALWAYS_ON
    ALWAYS_ON = True
    state = storage.load(config.DATA_FILE, token)
    saved = storage.snapshot(state)
    scrape_task = None
    webhook_deleted = False
    async with Bot(token) as bot:
        await register_commands(bot, state)
        log.info("Bot is running. Press Ctrl+C to stop.")
        while True:
            try:
                if scrape_task is None and scrape_is_due(state):
                    log.info("Checking the job sites in the background")
                    scrape_task = asyncio.create_task(
                        asyncio.to_thread(scrapers.run_all, list(config.ENABLED_SITES)))

                updates = await bot.get_updates(offset=state["offset"] or None, timeout=25,
                                                allowed_updates=["message"])
                for update in updates:
                    state["offset"] = update.update_id + 1
                    try:
                        await handle_update(bot, state, update)
                    except Exception:
                        log.exception("Error while answering a message")

                if scrape_task is not None and scrape_task.done():
                    try:
                        apply_scrape_results(state, scrape_task.result())
                        await send_notifications(bot, state)
                        prune(state)
                    except Exception:
                        log.exception("Error after the site check")
                    scrape_task = None

            except Conflict:
                if not webhook_deleted:
                    log.warning("A webhook was set; deleting it so the bot can read messages")
                    await bot.delete_webhook()
                    webhook_deleted = True
                else:
                    log.error("Another copy of the bot is reading messages. Disable the GitHub "
                              "Actions workflow so only this server runs the bot.")
                    await asyncio.sleep(30)
            except NetworkError as error:   # includes timeouts; the internet hiccupped
                log.warning("Network problem talking to Telegram (%s); retrying in 5 s", error)
                await asyncio.sleep(5)

            current = storage.snapshot(state)
            if current != saved:
                storage.save(config.DATA_FILE, token, state)
                saved = current


def main():
    token = config.TELEGRAM_BOT_TOKEN.strip()
    if not token:
        log.error("TELEGRAM_BOT_TOKEN is not set.")
        return 1
    try:
        if "--forever" in sys.argv:
            asyncio.run(run_forever(token))
        else:
            asyncio.run(run(token))
    except InvalidToken:
        log.error("Telegram rejected the token. Check TELEGRAM_BOT_TOKEN.")
        return 1
    except KeyboardInterrupt:
        log.info("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
