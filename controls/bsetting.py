"""
controls/bsetting.py

Admin-only bot configuration.

Supported settings:
    log_channel
    force_sub_channel
    diskwala_api
    terabox_cookie
    string_session

Diskwala API keys are stored only.
No Diskwala API request is made.

Terabox credentials are accepted as:
    - Raw ndus value
    - ndus=VALUE
    - Cookie header text
    - Netscape cookies.txt document
    - Plain text cookie document

Cookie documents are processed in memory.
"""

import asyncio
import logging
import re

from pyrogram import Client, enums, filters

from core import client as core_client
from core import dbmain

from handlers import callback, resolver, toolkits


log = logging.getLogger("bsetting")

PM = enums.ParseMode.DISABLED

MAX_COOKIE_FILE = 1024 * 1024
MIN_SESSION_LEN = 100

COOKIE_CHECK_TIMEOUT = 40


async def _delete_input(message):
    """
    Delete an admin input message without logging its content.

    Returns True when Telegram accepts the deletion.
    """

    try:
        result = await message.delete()

        return result is not False

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Admin input deletion failed: %s",
            type(exc).__name__,
        )

        return False


async def _send_notice(bot, chat_id, text):
    """
    Send a fixed, non-sensitive admin notification.
    """

    try:
        await bot.send_message(
            chat_id,
            text,
            parse_mode=PM,
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Admin notice failed: %s",
            type(exc).__name__,
        )


async def _waiting(_, __, message):
    """
    Match private messages from an admin with a pending prompt.

    Expired prompts are intentionally matched as well, so their next
    incoming message can be deleted instead of reaching the uploader.
    """

    user = message.from_user

    if user is None:
        return False

    if not toolkits.is_admin(user.id):
        return False

    if message.chat.type != enums.ChatType.PRIVATE:
        return False

    if message.chat.id != user.id:
        return False

    return user.id in callback.WAIT


waiting_filter = filters.create(_waiting)


@Client.on_message(
    filters.command("bsetting")
    & filters.incoming,
    group=-3,
)
async def bsetting_cmd(bot, message):
    """
    Open the admin configuration menu.
    """

    user = message.from_user

    if user is None or not toolkits.is_admin(user.id):
        await _send_notice(
            bot,
            message.chat.id,
            "This command is for the admin only.",
        )

        message.stop_propagation()

    if message.chat.type != enums.ChatType.PRIVATE:
        await _delete_input(message)

        await _send_notice(
            bot,
            message.chat.id,
            "Please use /bsetting in private chat with the bot.",
        )

        message.stop_propagation()

    deleted = await _delete_input(message)

    try:
        async with callback.ADMIN_LOCK:
            callback.WAIT.pop(user.id, None)

            note = ""

            if not deleted:
                note = (
                    "Telegram could not delete your command. "
                    "Please remove it manually."
                )

            await callback.show_bs_menu(
                bot,
                message.chat.id,
                note=note,
            )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Admin menu opening failed: %s",
            type(exc).__name__,
        )

        await _send_notice(
            bot,
            message.chat.id,
            "Could not open bot settings. Please try again.",
        )

    message.stop_propagation()


def _parse_chat(text):
    """
    Parse a Telegram channel ID, username or public channel URL.
    """

    text = (text or "").strip()

    if not text:
        return None

    if re.fullmatch(r"-?\d+", text):
        try:
            value = int(text)

        except ValueError:
            return None

        if value == 0:
            return None

        return value

    match = re.fullmatch(
        r"(?:https?://)?(?:www\.)?t\.me/"
        r"([A-Za-z][A-Za-z0-9_]{3,31})/?",
        text,
        flags=re.IGNORECASE,
    )

    if match:
        return "@" + match.group(1)

    if re.fullmatch(
        r"@?[A-Za-z][A-Za-z0-9_]{3,31}",
        text,
    ):
        if text.startswith("@"):
            return text

        return "@" + text

    return None


async def _check_log_channel(bot, text):
    """
    Check that the bot can post in the configured log channel.
    """

    chat_ref = _parse_chat(text)

    if chat_ref is None:
        return (
            None,
            "Send a valid channel ID, username or public channel URL.",
        )

    try:
        chat = await bot.get_chat(chat_ref)

        if chat.type not in (
            enums.ChatType.CHANNEL,
            enums.ChatType.SUPERGROUP,
        ):
            return (
                None,
                "The log destination must be a channel or supergroup.",
            )

        test_message = await bot.send_message(
            chat.id,
            "Log channel permission test.",
            parse_mode=PM,
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Log channel permission check failed: %s",
            type(exc).__name__,
        )

        return (
            None,
            "The bot cannot post in this channel. "
            "Add it as an administrator with permission to post messages.",
        )

    try:
        await test_message.delete()

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.info(
            "Log channel test cleanup failed: %s",
            type(exc).__name__,
        )

    return (
        chat.id,
        "Log Channel saved.",
    )


async def _check_force_sub(bot, text):
    """
    Check access and administrator permissions in the force-sub channel.
    """

    chat_ref = _parse_chat(text)

    if chat_ref is None:
        return (
            None,
            "Send a valid channel ID, username or public channel URL.",
        )

    try:
        chat = await bot.get_chat(chat_ref)

        if chat.type not in (
            enums.ChatType.CHANNEL,
            enums.ChatType.SUPERGROUP,
        ):
            return (
                None,
                "The force-sub destination must be a channel or supergroup.",
            )

        member = await bot.get_chat_member(
            chat.id,
            "me",
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Force-sub channel check failed: %s",
            type(exc).__name__,
        )

        return (
            None,
            "The bot cannot access this channel. "
            "Add the bot as an administrator first.",
        )

    if member.status not in (
        enums.ChatMemberStatus.ADMINISTRATOR,
        enums.ChatMemberStatus.OWNER,
    ):
        return (
            None,
            "The bot must be an administrator in this channel.",
        )

    return (
        chat.id,
        "Force Sub Channel saved.",
    )


def _check_diskwala(text):
    """
    Store a nonempty Diskwala API key.

    Diskwala does not provide a documented public API for this
    integration. No endpoint or authentication method is assumed.
    """

    value = (text or "").strip()

    if not value:
        return (
            None,
            "The Diskwala API key cannot be empty.",
        )

    return (
        value,
        "Diskwala API key saved. "
        "The browser resolver does not require or use this key.",
    )


async def _read_cookie_file(bot, message):
    """
    Download and decode a small text document entirely in memory.
    """

    document = message.document

    if document is None:
        return (
            None,
            "Please send a text document.",
        )

    filename = (document.file_name or "").strip().lower()

    mime_type = (
        getattr(document, "mime_type", None) or ""
    ).lower()

    if not (
        filename.endswith(".txt")
        or mime_type == "text/plain"
    ):
        return (
            None,
            "Please send cookies.txt or another plain text file.",
        )

    file_size = document.file_size

    if file_size is None or file_size <= 0:
        return (
            None,
            "The cookie file is empty or has an unknown size.",
        )

    if file_size > MAX_COOKIE_FILE:
        return (
            None,
            "The cookie file must not exceed 1 MiB.",
        )

    memory_file = None

    try:
        memory_file = await bot.download_media(
            message,
            in_memory=True,
        )

        if memory_file is None:
            return (
                None,
                "Could not download the cookie file.",
            )

        memory_file.seek(0)

        content = memory_file.read(
            MAX_COOKIE_FILE + 1
        )

        if not content:
            return (
                None,
                "The cookie file is empty.",
            )

        if len(content) > MAX_COOKIE_FILE:
            return (
                None,
                "The cookie file must not exceed 1 MiB.",
            )

        try:
            if content.startswith(
                (b"\xff\xfe", b"\xfe\xff")
            ):
                raw = content.decode("utf-16")

            else:
                raw = content.decode("utf-8-sig")

        except UnicodeDecodeError:
            return (
                None,
                "Could not decode the cookie file. "
                "Please use a UTF-8 text file.",
            )

        if "\x00" in raw:
            return (
                None,
                "The document does not appear to be a plain text file.",
            )

        return raw, ""

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Cookie document processing failed: %s",
            type(exc).__name__,
        )

        return (
            None,
            "Could not read the cookie file. Please try again.",
        )

    finally:
        if memory_file is not None:
            try:
                memory_file.close()

            except Exception:
                pass


async def _check_terabox(raw):
    """
    Extract and verify the ndus cookie.

    Only the extracted ndus value is returned for MongoDB storage.
    The entire cookie export is never stored.

    Validation occurs before committing the replacement value so an
    invalid cookie cannot overwrite an existing working credential.
    """

    if not isinstance(raw, str) or not raw.strip():
        return (
            None,
            "The Terabox cookie cannot be empty.",
        )

    try:
        cookie = resolver.parse_cookie_text(raw)

    except Exception as exc:
        log.warning(
            "Terabox cookie parsing failed: %s",
            type(exc).__name__,
        )

        return (
            None,
            "Could not extract the ndus cookie.",
        )

    if not isinstance(cookie, str):
        return (
            None,
            "No ndus value was found. "
            "Send the raw ndus value, ndus=VALUE or cookies.txt.",
        )

    cookie = cookie.strip()

    if not cookie:
        return (
            None,
            "The extracted ndus value is empty.",
        )

    if any(
        character.isspace()
        for character in cookie
    ):
        return (
            None,
            "The extracted ndus value contains invalid whitespace.",
        )

    if any(
        character in cookie
        for character in ("\r", "\n", "\x00", ";")
    ):
        return (
            None,
            "The extracted ndus value is invalid.",
        )

    try:
        ok, _ = await asyncio.wait_for(
            resolver.check_terabox_cookie(cookie),
            timeout=COOKIE_CHECK_TIMEOUT,
        )

    except asyncio.TimeoutError:
        return (
            None,
            "Terabox verification timed out. "
            "The existing cookie was not changed.",
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Terabox cookie verification failed: %s",
            type(exc).__name__,
        )

        return (
            None,
            "Could not contact Terabox to verify the cookie. "
            "Please try again later.",
        )

    if not ok:
        return (
            None,
            "Terabox could not verify this ndus cookie. "
            "It may be invalid, expired or temporarily unavailable. "
            "The existing cookie was not changed.",
        )

    return (
        cookie,
        "Terabox ndus cookie verified and saved.",
    )


def _check_session(text):
    """
    Perform basic local validation of a Pyrogram string session.
    """

    value = (text or "").strip()

    if len(value) < MIN_SESSION_LEN:
        return (
            None,
            "This does not look like a valid Pyrogram string session.",
        )

    if any(
        character.isspace()
        for character in value
    ):
        return (
            None,
            "The string session must not contain whitespace.",
        )

    return (
        value,
        "String Session saved.",
    )


async def _activate_session():
    """
    Restart the optional Telegram user client after a session change.
    """

    try:
        running = await core_client.restart_user()

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Optional Telegram client restart failed: %s",
            type(exc).__name__,
        )

        return (
            "The string session was saved, but the user client "
            "could not start. Normal mode remains active."
        )

    if not running:
        return (
            "The string session was saved, but Telegram could not "
            "authorize it. Normal mode remains active."
        )

    if not core_client.state.get("premium"):
        return (
            "String Session saved. The account is not Premium. "
            "Normal mode (2000 MiB) remains active."
        )

    log_channel = await dbmain.get_bot_setting(
        "log_channel"
    )

    if not log_channel:
        return (
            "Premium account connected. Set the Log Channel "
            "to enable uploads up to 4000 MiB."
        )

    return (
        "Premium account connected. "
        "Premium mode (4000 MiB) is configured. "
        "Make sure this account can post in the Log Channel."
    )


async def _validate_value(bot, code, raw):
    """
    Dispatch validation according to the selected setting.
    """

    if code == "log":
        return await _check_log_channel(
            bot,
            raw,
        )

    if code == "fsub":
        return await _check_force_sub(
            bot,
            raw,
        )

    if code == "dw":
        return _check_diskwala(raw)

    if code == "tb":
        return await _check_terabox(raw)

    if code == "ss":
        return _check_session(raw)

    return (
        None,
        "Unknown configuration option.",
    )


@Client.on_message(
    filters.private
    & filters.incoming
    & waiting_filter,
    group=-2,
)
async def bsetting_input(bot, message):
    """
    Consume one admin input while a /bsetting prompt is active.

    The incoming message never reaches ordinary download handlers.
    """

    user_id = message.from_user.id

    original_entry = callback.WAIT.get(user_id)

    raw = None
    read_error = ""
    deleted = False

    try:
        if original_entry is not None:
            code = original_entry.get("code")

            if message.document is not None:
                if code == "tb":
                    raw, read_error = await _read_cookie_file(
                        bot,
                        message,
                    )

                else:
                    read_error = (
                        "Please send this setting as plain text."
                    )

            elif message.text is not None:
                raw = message.text

            else:
                read_error = (
                    "Unsupported input. Send plain text or a "
                    "Terabox cookies.txt document."
                )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Admin input reading failed: %s",
            type(exc).__name__,
        )

        read_error = (
            "Could not read your input. Please try again."
        )

    finally:
        deleted = await _delete_input(message)

    try:
        async with callback.ADMIN_LOCK:
            entry = callback.wait_active(user_id)

            if entry is None or entry is not original_entry:
                notice = (
                    "This settings request expired or was cancelled. "
                    "Open /bsetting again."
                )

                if not deleted:
                    notice += (
                        "\nTelegram could not delete your input. "
                        "Remove it manually."
                    )

                await _send_notice(
                    bot,
                    message.chat.id,
                    notice,
                )

                message.stop_propagation()

            callback.WAIT.pop(user_id, None)

            code = entry["code"]

            if code not in callback.KEYS:
                await _send_notice(
                    bot,
                    message.chat.id,
                    "Unknown setting. Open /bsetting again.",
                )

                message.stop_propagation()

            key, label, _ = callback.KEYS[code]

            if read_error:
                value = None
                note = read_error

            else:
                value, note = await _validate_value(
                    bot,
                    code,
                    raw,
                )

            raw = None

            if value is not None:
                try:
                    await dbmain.set_bot_setting(
                        key,
                        value,
                    )

                except asyncio.CancelledError:
                    raise

                except Exception as exc:
                    log.warning(
                        "Bot setting storage failed for %s: %s",
                        key,
                        type(exc).__name__,
                    )

                    note = (
                        label
                        + " could not be saved. "
                        "Please check the database and try again."
                    )

                else:
                    if code == "ss":
                        note = await _activate_session()

            else:
                note = (
                    label
                    + " was not saved.\n"
                    + note
                    + "\nTap Set or Change to try again."
                )

            value = None

            if not deleted:
                note += (
                    "\n\nWarning: Telegram could not delete your "
                    "input message. Please remove it manually."
                )

            await callback.show_bs_menu(
                bot,
                entry["chat_id"],
                entry["menu_id"],
                note=note,
            )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Admin setting operation failed: %s",
            type(exc).__name__,
        )

        notice = (
            "Could not complete this settings operation. "
            "Please reopen /bsetting."
        )

        if not deleted:
            notice += (
                "\nTelegram could not delete your input. "
                "Remove it manually."
            )

        await _send_notice(
            bot,
            message.chat.id,
            notice,
        )

    finally:
        raw = None
        value = None

    message.stop_propagation()
