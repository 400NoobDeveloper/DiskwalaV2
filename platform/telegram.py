"""
platform/telegram.py

Loaded as core.client by bot.py.

Telegram clients:
    - In-memory Telegram bot client.
    - Optional Premium user client using a MongoDB string session.

Upload limits:
    - Normal: 2000 MiB.
    - Premium: 4000 MiB.

The optional user client is used only when a valid Premium
session and a configured Log Channel are available.
"""

import asyncio
import logging

from pyrogram import Client

from core import config, dbmain


log = logging.getLogger("client")


MIB = 1024 * 1024

LIMIT_NORMAL = 2000 * MIB
LIMIT_PREMIUM = 4000 * MIB


BOT_WORKERS = 16

SLEEP_THRESHOLD = 10

BOT_MAX_TRANSMISSIONS = 4
USER_MAX_TRANSMISSIONS = 4


def tgcrypto_ok():
    """
    Return whether TgCrypto is importable.
    """

    try:
        import tgcrypto

        return tgcrypto is not None

    except ImportError:
        return False


bot = Client(
    name="bot",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
    in_memory=True,
    plugins={
        "root": "controls",
    },
    workers=BOT_WORKERS,
    sleep_threshold=SLEEP_THRESHOLD,
    max_concurrent_transmissions=BOT_MAX_TRANSMISSIONS,
)


state = {
    "user": None,
    "premium": False,
    "user_name": "",
}


_user_lock = asyncio.Lock()


async def _tell_admin(text):
    """
    Send a non-sensitive operational notice to the admin.
    """

    try:
        await bot.send_message(
            config.ADMIN_ID,
            text,
        )

    except Exception as exc:
        log.warning(
            "Could not notify admin: %s",
            type(exc).__name__,
        )


def _clear_user_state():
    """
    Reset optional user-client state.
    """

    state["user"] = None
    state["premium"] = False
    state["user_name"] = ""


async def _dispose_user(user):
    """
    Stop a running user client or disconnect a partially
    initialized client without exposing session information.
    """

    if user is None:
        return

    try:
        if getattr(user, "is_initialized", False):
            await user.stop()

        elif getattr(user, "is_connected", False):
            await user.disconnect()

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Optional user client cleanup failed: %s",
            type(exc).__name__,
        )


async def _start_user_unlocked():
    """
    Start the optional Telegram user client.

    This function is called while the user-client lock is held.
    """

    current = state.get("user")

    if current is not None:
        if getattr(current, "is_connected", False):
            return True

        _clear_user_state()

        await _dispose_user(current)

    session = await dbmain.get_bot_setting(
        "string_session"
    )

    if not isinstance(session, str):
        _clear_user_state()
        return False

    session = session.strip()

    if not session:
        _clear_user_state()
        return False

    user = None

    try:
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

        authorized = await user.connect()

        if not authorized:
            raise RuntimeError(
                "The saved user session is not authorized."
            )

        me = await user.get_me()

        if me is None or getattr(me, "is_bot", False):
            raise RuntimeError(
                "A Telegram user session is required."
            )

        user.me = me

        await user.initialize()

        state["user"] = user

        state["premium"] = bool(
            getattr(me, "is_premium", False)
        )

        state["user_name"] = (
            getattr(me, "first_name", None) or ""
        )

    except asyncio.CancelledError:
        _clear_user_state()

        await _dispose_user(user)

        raise

    except Exception as exc:
        _clear_user_state()

        await _dispose_user(user)

        log.warning(
            "Optional user client failed to start: %s",
            type(exc).__name__,
        )

        await _tell_admin(
            "The saved string session could not be started.\n\n"
            "Normal mode is active (2000 MiB).\n"
            "Please update the string session through /bsetting."
        )

        return False

    if not state["premium"]:
        await _tell_admin(
            "The saved Telegram account is not Premium.\n\n"
            "Normal mode is active (2000 MiB)."
        )

    return True


async def start_user():
    """
    Start the optional user client.

    Returns True when a usable Telegram user client is running.
    Premium status is stored separately in state["premium"].
    """

    async with _user_lock:
        return await _start_user_unlocked()


async def _stop_user_unlocked():
    """
    Stop the optional user client while holding the client lock.
    """

    user = state.get("user")

    _clear_user_state()

    await _dispose_user(user)


async def stop_user():
    """
    Stop the optional Telegram user client.
    """

    async with _user_lock:
        await _stop_user_unlocked()


async def restart_user():
    """
    Reload the saved user session after a /bsetting change.
    """

    async with _user_lock:
        await _stop_user_unlocked()

        return await _start_user_unlocked()


async def check_premium(notify=True):
    """
    Refresh the Premium status of the running user client.

    Any failure safely falls back to normal upload limits.
    """

    async with _user_lock:
        user = state.get("user")

        if user is None:
            state["premium"] = False
            state["user_name"] = ""

            return False

        if not getattr(user, "is_connected", False):
            state["premium"] = False
            state["user_name"] = ""

            return False

        try:
            me = await user.get_me()

            state["premium"] = bool(
                me is not None
                and not getattr(me, "is_bot", False)
                and getattr(me, "is_premium", False)
            )

            state["user_name"] = (
                getattr(me, "first_name", None) or ""
            )

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            log.warning(
                "Premium status check failed: %s",
                type(exc).__name__,
            )

            state["premium"] = False

        premium = state["premium"]

    if not premium and notify:
        await _tell_admin(
            "The string session account is not Premium "
            "or its Premium status could not be verified.\n\n"
            "Normal mode is active (2000 MiB)."
        )

    return premium


async def get_limit():
    """
    Return (limit_bytes, premium_mode).

    Premium mode requires:
        - A connected Telegram user client.
        - A verified Premium account.
        - A configured Log Channel.

    Without these requirements, normal mode is used.
    """

    user = state.get("user")

    if user is None:
        return LIMIT_NORMAL, False

    if not state.get("premium"):
        return LIMIT_NORMAL, False

    if not getattr(user, "is_connected", False):
        return LIMIT_NORMAL, False

    log_channel = await dbmain.get_bot_setting(
        "log_channel"
    )

    if not log_channel:
        return LIMIT_NORMAL, False

    return LIMIT_PREMIUM, True


def get_user_client():
    """
    Return the currently running optional user client.
    """

    return state.get("user")
