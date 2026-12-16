"""
platform/database.py

Loaded as core.dbmain by bot.py.

Async MongoDB storage using Motor.

Collections:
    users
        Telegram user information and individual preferences.

    settings
        Bot-wide configuration managed through /bsetting.

User settings (/usettings):
    video_as_document   False = send videos as videos, True = as files.
    thumbnail           Telegram file_id of the user's custom thumbnail.

Download speed is no longer a user setting (fixed at Max in the uploader).
"""

import time

from motor.motor_asyncio import AsyncIOMotorClient

from core import config


DB_NAME = "teradiskbot"


USER_DEFAULTS = {
    "video_as_document": False,
}


USER_ALLOWED = {
    "video_as_document": (True, False),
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
    """
    Connect to MongoDB and prepare the existing collections.
    """

    global _client, _db

    _client = AsyncIOMotorClient(
        config.DATABASE_URI,
        serverSelectionTimeoutMS=15000,
    )

    try:
        await _client.admin.command("ping")

        _db = _client[DB_NAME]

        await _db.users.create_index(
            "user_id",
            unique=True,
        )

        await _db.settings.create_index(
            "key",
            unique=True,
        )

    except Exception:
        _client.close()

        _client = None
        _db = None

        raise


def close():
    """
    Close the MongoDB client.
    """

    global _client, _db

    if _client is not None:
        _client.close()

    _client = None
    _db = None


def _need_db():
    """
    Return the connected database.
    """

    if _db is None:
        raise RuntimeError(
            "Database is not connected."
        )

    return _db


async def add_user(user_id, name=""):
    """
    Create a user record or update the existing display name.

    Do not overwrite previously saved preferences.
    """

    db = _need_db()

    user_id = int(user_id)

    await db.users.update_one(
        {
            "user_id": user_id,
        },
        {
            "$setOnInsert": {
                "user_id": user_id,
                "joined": int(time.time()),
            },
            "$set": {
                "name": str(name or "")[:64],
            },
        },
        upsert=True,
    )


async def get_user(user_id):
    """
    Return a Telegram user's database record.
    """

    db = _need_db()

    return await db.users.find_one(
        {
            "user_id": int(user_id),
        }
    )


async def count_users():
    """
    Return the number of registered users.
    """

    db = _need_db()

    return await db.users.count_documents({})


async def get_user_settings(user_id):
    """
    Merge saved preferences with the current defaults.

    Old speed_mode and thumb_quality values stay in MongoDB
    but are ignored.
    """

    doc = await get_user(user_id)

    if not isinstance(doc, dict):
        doc = {}

    saved = doc.get("settings")

    if not isinstance(saved, dict):
        saved = {}

    result = USER_DEFAULTS.copy()

    for key, allowed_values in USER_ALLOWED.items():
        if key not in saved:
            continue

        value = saved[key]

        if value in allowed_values:
            result[key] = value

    return result


async def set_user_setting(user_id, key, value):
    """
    Save one supported user preference.
    """

    if key not in USER_ALLOWED:
        raise ValueError(
            "Unknown user setting: " + str(key)
        )

    if value not in USER_ALLOWED[key]:
        raise ValueError(
            "Invalid value for " + str(key)
        )

    db = _need_db()

    user_id = int(user_id)

    await db.users.update_one(
        {
            "user_id": user_id,
        },
        {
            "$setOnInsert": {
                "user_id": user_id,
                "joined": int(time.time()),
            },
            "$set": {
                "settings." + key: value,
            },
        },
        upsert=True,
    )


async def get_thumbnail(user_id):
    """
    Return the Telegram file_id of the user's custom thumbnail,
    or None when no thumbnail is set.
    """

    doc = await get_user(user_id)

    if not isinstance(doc, dict):
        return None

    saved = doc.get("settings")

    if not isinstance(saved, dict):
        return None

    value = saved.get("thumbnail")

    if isinstance(value, str) and value:
        return value

    return None


async def set_thumbnail(user_id, file_id):
    """
    Save the Telegram file_id of the user's custom thumbnail.
    """

    file_id = str(file_id or "").strip()

    if not file_id:
        raise ValueError(
            "Invalid thumbnail file_id"
        )

    db = _need_db()

    user_id = int(user_id)

    await db.users.update_one(
        {
            "user_id": user_id,
        },
        {
            "$setOnInsert": {
                "user_id": user_id,
                "joined": int(time.time()),
            },
            "$set": {
                "settings.thumbnail": file_id,
            },
        },
        upsert=True,
    )


async def get_bot_setting(key, default=None):
    """
    Return a bot-wide setting managed through /bsetting.

    Missing settings return the supplied default.
    """

    if key not in BOT_KEYS:
        raise ValueError(
            "Unknown bot setting: " + str(key)
        )

    db = _need_db()

    doc = await db.settings.find_one(
        {
            "key": key,
        }
    )

    if not doc:
        return default

    return doc.get("value", default)


async def set_bot_setting(key, value):
    """
    Store a bot-wide setting.

    Secret values must never be included in log messages.
    Masking is performed by the admin menu before display.
    """

    if key not in BOT_KEYS:
        raise ValueError(
            "Unknown bot setting: " + str(key)
        )

    db = _need_db()

    await db.settings.update_one(
        {
            "key": key,
        },
        {
            "$set": {
                "key": key,
                "value": value,
                "updated": int(time.time()),
            },
        },
        upsert=True,
    )


async def delete_bot_setting(key):
    """
    Remove a bot-wide setting.
    """

    if key not in BOT_KEYS:
        raise ValueError(
            "Unknown bot setting: " + str(key)
        )

    db = _need_db()

    await db.settings.delete_one(
        {
            "key": key,
        }
    )
