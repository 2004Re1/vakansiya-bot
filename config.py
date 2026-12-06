"""
Settings for the vacancy bot.
Change values here instead of editing the other files.
"""
import os
from datetime import timedelta, timezone

# The bot token comes from an environment variable (a GitHub secret).
# Never write the token itself in any file.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")

# Sites the bot checks, in the order they are shown in Telegram.
# To switch a site off, delete its line or put a # in front of it.
# The name must match a key in SCRAPERS at the bottom of scrapers.py.
ENABLED_SITES = [
    "jobsearch.az",
    # "smartjob.az",   # off: it blocks requests from the Azure server (403)
    "busy.az",
    "work.az",
    "boss.az",
    "cyberjob.az",
    "hellojob.az",
    "glorri.az",
    "careers.bir.az",
]

# Only vacancies posted in the last N days are shown.
MAX_AGE_DAYS = 14

# How often the job sites are checked, in hours.
# The bot itself runs every ~5 minutes; runs in between only answer messages.
SCRAPE_EVERY_HOURS = 3

# Read at most this many list pages per site.
MAX_PAGES = 3

# Be polite to the job sites.
REQUEST_TIMEOUT = 15            # seconds to wait for a site to answer
PAUSE_BETWEEN_REQUESTS = 1.5    # seconds between two requests to the same site
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# The bot's memory. The GitHub workflow commits this file after each run.
DATA_FILE = "bot_data.enc"

# Telegram allows 4096 characters per message; we stay a little below that.
MAX_MESSAGE_LENGTH = 4000

# Baku time: UTC+4 (Azerbaijan has no daylight saving time).
BAKU_TZ = timezone(timedelta(hours=4))
