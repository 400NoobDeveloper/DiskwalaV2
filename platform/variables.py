"""
core/config.py

Reads and validates the environment variables.

Required (the bot starts with only these five):
  API_ID, API_HASH, BOT_TOKEN, DATABASE_URI, ADMIN_ID

Optional:
  PORT        health-check web server port (default 8080;
              Render, Koyeb and Heroku set it for you)
  LOG_LEVEL   INFO (default), DEBUG, WARNING, ERROR

Everything else (Log Channel, Force Sub Channel, Diskwala API key,
Terabox cookie, String Session) is set from the bot with /bsetting
and is stored in MongoDB, not in environment variables.

On a VPS a .env file next to bot.py is loaded when python-dotenv is installed.
Secrets are never printed. Error messages list variable names only.
"""

import os
import re

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _env(name):
    return os.getenv(name, "").strip().strip("\"'").strip()


_missing = []
_invalid = []


def _text(name, check=None, problem="is not valid"):
    value = _env(name)
    if not value:
        _missing.append(name)
        return ""
    if check is not None and not check(value):
        _invalid.append(name + " " + problem)
        return ""
    return value


def _number(name, minimum=1, maximum=None, default=None):
    value = _env(name)
    if not value:
        if default is not None:
            return default
        _missing.append(name)
        return 0
    try:
        number = int(value)
    except ValueError:
        _invalid.append(name + " must be a whole number")
        return 0
    if number < minimum or (maximum is not None and number > maximum):
        _invalid.append(name + " is out of range")
        return 0
    return number


API_ID = _number("API_ID")
API_HASH = _text("API_HASH", lambda v: re.fullmatch(r"[0-9A-Za-z]{16,64}", v) is not None,
                 "must be the API hash from my.telegram.org")
BOT_TOKEN = _text("BOT_TOKEN", lambda v: re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{20,}", v) is not None,
                  "must look like 123456:ABC... (from @BotFather)")
DATABASE_URI = _text("DATABASE_URI", lambda v: v.startswith(("mongodb://", "mongodb+srv://")),
                     "must start with mongodb:// or mongodb+srv://")
ADMIN_ID = _number("ADMIN_ID")
PORT = _number("PORT", minimum=1, maximum=65535, default=8080)
LOG_LEVEL = (_env("LOG_LEVEL") or "INFO").upper()

if _missing or _invalid:
    lines = ["Configuration error."]
    if _missing:
        lines.append("Missing environment variables: " + ", ".join(_missing))
    if _invalid:
        lines.append("Invalid: " + "; ".join(_invalid))
    lines.append("Required: API_ID, API_HASH, BOT_TOKEN, DATABASE_URI, ADMIN_ID")
    raise SystemExit("\n".join(lines))
