"""
core/client.py

Bot client (in-memory session) and optional Premium user client.
Holds the upload speed client settings and the limit mode.
"""

import logging

from pyrogram import Client

from core import config, dbmain

log = logging.getLogger("client")

LIMIT_NORMAL = 2097152000    # 2000 MiB, Telegram maximum for normal accounts and bots
LIMIT_PREMIUM = 4194304000   # 4000 MiB, Telegram maximum for Premium accounts

# Upload speed settings. Only parameters that exist in Pyrogram 2.x / Pyrofork.
BOT_WORKERS = 16
SLEEP_THRESHOLD = 10                 # FloodWait above this is raised to our own handler
BOT_MAX_TRANSMISSIONS = 4            # parallel file uploads or downloads per client
USER_MAX_TRANSMISSIONS = 4


def tgcrypto_ok():
    try:
        import tgcrypto  # noqa: F401
        return True
    except ImportError:
        return False


bot = Client(
    name="bot",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
    in_memory=True,
    plugins=dict(root="plugins"),
    workers=BOT_WORKERS,
    sleep_threshold=SLEEP_THRESHOLD,
    max_concurrent_transmissions=BOT_MAX_TRANSMISSIONS,
)

state = {
    "user": None,       # running user Client or None
    "premium": False,   # last result of get_me().is_premium
    "user_name": "",
}


async def _tell_admin(text):
    try:
        await bot.send_message(config.ADMIN_ID, text)
    except Exception as exc:
        log.warning("Could not message admin: %s", type(exc).__name__)


async def start_user():
    """Start the user client if a string session is saved. Returns True when running."""
    session = await dbmain.get_bot_setting("string_session")
    if not session:
        state["user"] = None
        state["premium"] = False
        return False

    user = Client(
        name="user",
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        session_string=session,
        in_memory=True,
        no_updates=True,
        sleep_threshold=SLEEP_THRESHOLD,
        max_concurrent_transmissions=USER_MAX_TRANSMISSIONS,
    )
    try:
        await user.start()
    except Exception as exc:
        log.warning("User client failed to start: %s", type(exc).__name__)
        state["user"] = None
        state["premium"] = False
        await _tell_admin("The string session could not start. Normal mode is used. Please set a new string session.")
        return False

    state["user"] = user
    await check_premium(notify=True)
    return True


async def stop_user():
    user = state.get("user")
    state["user"] = None
    state["premium"] = False
    state["user_name"] = ""
    if user is not None:
        try:
            await user.stop()
        except Exception as exc:
            log.warning("User client stop error: %s", type(exc).__name__)


async def restart_user():
    await stop_user()
    return await start_user()


async def check_premium(notify=True):
    """Refresh Premium status. Falls back to normal mode on any problem."""
    user = state.get("user")
    if user is None:
        state["premium"] = False
        return False
    try:
        me = await user.get_me()
        state["premium"] = bool(getattr(me, "is_premium", False))
        state["user_name"] = me.first_name or ""
    except Exception as exc:
        log.warning("Premium check failed: %s", type(exc).__name__)
        state["premium"] = False

    if not state["premium"] and notify:
        await _tell_admin("The string session account is not Premium or cannot be checked. Normal mode (2000 MiB) is used.")
    return state["premium"]


async def get_limit():
    """
    Returns (limit_bytes, premium_mode).
    Premium mode needs: running user client, Premium account, Log Channel set.
    """
    log_channel = await dbmain.get_bot_setting("log_channel")
    if state.get("user") is not None and state.get("premium") and log_channel:
        return LIMIT_PREMIUM, True
    return LIMIT_NORMAL, False


def get_user_client():
    return state.get("user")
