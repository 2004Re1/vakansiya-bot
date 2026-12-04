"""
The bot's memory: registered users, which vacancies each user has already seen,
and the vacancies from the last scrape.

Everything is kept in one file (bot_data.enc). After every run the GitHub
workflow commits that file back to the repository, so it survives restarts.
The repository is public, so the file is encrypted with a key made from the bot
token: anyone can see the file exists, but only someone with the token can read it.
"""

import base64
import hashlib
import json
import logging
import os
import zlib

from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger("storage")


def empty_state():
    return {
        "version": 1,
        "offset": 0,              # id of the next Telegram update to read
        "users": {},              # chat id -> {"notify": bool, "seen": [vacancy keys]}
        "vacancies": {},          # site -> vacancies from the last successful scrape
        "first_seen": {},         # vacancy key -> {"f": first day seen, "l": last day seen}
        "sites": {},              # site -> {"ok", "checked", "last_ok", "count", "error"}
        "last_scrape": None,      # when the sites were last checked (ISO time)
        "commands_version": "",   # lets us register the "/" menu only when it changes
    }


def _cipher(token):
    key = hashlib.sha256(("vakansiya-bot-data:" + token).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def load(path, token):
    """Read and decrypt the data file. Starts fresh if there is none."""
    if not os.path.exists(path):
        log.info("No data file yet - starting with empty data")
        return empty_state()
    try:
        with open(path, "rb") as f:
            data = json.loads(zlib.decompress(_cipher(token).decrypt(f.read())))
    except InvalidToken:
        log.warning("Could not decrypt %s (was the bot token changed?). Starting with "
                    "empty data; users need to send /start again.", path)
        return empty_state()
    except (ValueError, zlib.error) as error:
        log.warning("Data file is damaged (%s). Starting with empty data.", error)
        return empty_state()
    state = empty_state()
    state.update(data)
    return state


def snapshot(state):
    """A text copy of the state, used to check whether anything changed."""
    return json.dumps(state, sort_keys=True, ensure_ascii=False)


def save(path, token, state):
    """Compress, encrypt and write the data file."""
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()
    blob = _cipher(token).encrypt(zlib.compress(raw, 9))
    temp_path = path + ".tmp"
    with open(temp_path, "wb") as f:
        f.write(blob)
    os.replace(temp_path, path)


def vacancy_key(vacancy):
    """Identify a vacancy by its URL, or by site + title + company when it has
    no URL. A short hash of that keeps the data file small."""
    base = vacancy.get("url") or \
        f"{vacancy.get('site')}|{vacancy.get('title')}|{vacancy.get('company')}"
    return hashlib.sha1(base.encode()).hexdigest()[:16]
