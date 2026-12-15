"""
core/dbmain.py

Async MongoDB access with motor.
Collections:
  users    - one document per Telegram user, holds per-user settings
  settings - one document per bot setting key
"""

import time

from motor.motor_asyncio import AsyncIOMotorClient

from core import config

DB_NAME = "teradiskbot"

USER_DEFAULTS = {
    "speed_mode": "fast",
    "video_as_document": False,
    "thumb_quality": "normal",
}

USER_ALLOWED = {
    "speed_mode": ("normal", "fast", "max"),
    "video_as_document": (True, False),
    "thumb_quality": ("normal", "hd", "4k"),
}

BOT_KEYS = (
    "log_channel",
    "force_sub_channel",
    "diskwala_api",
    "terabox_cookie",
    "string_session",
)

_client = None
_db = None


async def connect():
    global _client, _db
    _client = AsyncIOMotorClient(config.DATABASE_URI, serverSelectionTimeoutMS=15000)
    await _client.admin.command("ping")
    _db = _client[DB_NAME]
    await _db.users.create_index("user_id", unique=True)
    await _db.settings.create_index("key", unique=True)


def close():
    global _client, _db
    if _client is not None:
        _client.close()
    _client = None
    _db = None


def _need_db():
    if _db is None:
        raise RuntimeError("Database is not connected.")
    return _db


async def add_user(user_id, name=""):
    db = _need_db()
    await db.users.update_one(
        {"user_id": int(user_id)},
        {
            "$setOnInsert": {"user_id": int(user_id), "joined": int(time.time())},
            "$set": {"name": str(name)[:64]},
        },
        upsert=True,
    )


async def get_user(user_id):
    db = _need_db()
    return await db.users.find_one({"user_id": int(user_id)})


async def count_users():
    db = _need_db()
    return await db.users.count_documents({})


async def get_user_settings(user_id):
    doc = await get_user(user_id) or {}
    saved = doc.get("settings") or {}
    result = dict(USER_DEFAULTS)
    for key, value in saved.items():
        if key in USER_ALLOWED and value in USER_ALLOWED[key]:
            result[key] = value
    return result


async def set_user_setting(user_id, key, value):
    if key not in USER_ALLOWED:
        raise ValueError("Unknown user setting: " + key)
    if value not in USER_ALLOWED[key]:
        raise ValueError("Invalid value for " + key)
    db = _need_db()
    await db.users.update_one(
        {"user_id": int(user_id)},
        {
            "$setOnInsert": {"user_id": int(user_id), "joined": int(time.time())},
            "$set": {"settings." + key: value},
        },
        upsert=True,
    )


async def get_bot_setting(key, default=None):
    if key not in BOT_KEYS:
        raise ValueError("Unknown bot setting: " + key)
    db = _need_db()
    doc = await db.settings.find_one({"key": key})
    if not doc:
        return default
    return doc.get("value", default)


async def set_bot_setting(key, value):
    if key not in BOT_KEYS:
        raise ValueError("Unknown bot setting: " + key)
    db = _need_db()
    await db.settings.update_one(
        {"key": key},
        {"$set": {"key": key, "value": value, "updated": int(time.time())}},
        upsert=True,
    )


async def delete_bot_setting(key):
    if key not in BOT_KEYS:
        raise ValueError("Unknown bot setting: " + key)
    db = _need_db()
    await db.settings.delete_one({"key": key})
