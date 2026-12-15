"""
plugins/bsetting.py

/bsetting, ADMIN_ID only. Other users get a short "admin only" reply.

The menu and its Set, Change and Remove buttons (bs:...) live in
handlers/callback.py. This file handles:
  - the /bsetting command
  - the value the admin sends after tapping Set or Change
    (text, or a .txt / cookies.txt document for the Terabox cookie)

Rules:
  - Every message the admin sends here is deleted right after it is handled.
  - Secrets are never logged or printed. Menus show masked values only.
"""

import logging
import os
import re

from pyrogram import Client, enums, filters
from pyrogram.errors import RPCError

from core import client as core_client
from core import config, dbmain
from handlers import callback, resolver, toolkits

log = logging.getLogger("bsetting")

PM = enums.ParseMode.DISABLED
MAX_COOKIE_FILE = 1024 * 1024          # 1 MiB is far more than any cookies.txt
MIN_SESSION_LEN = 100                  # real Pyrogram string sessions are much longer
COMMANDS = ["settings", "usettings", "bsetting"]


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

async def _waiting(_, __, message):
    user = message.from_user
    if user is None or not toolkits.is_admin(user.id):
        return False
    return callback.wait_active(user.id) is not None


waiting_filter = filters.create(_waiting)


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("bsetting") & filters.incoming, group=0)
async def bsetting_cmd(bot, message):
    user = message.from_user
    if user is None or not toolkits.is_admin(user.id):
        try:
            await message.reply_text("This command is for the admin only.", parse_mode=PM)
        except RPCError:
            pass
        return
    if message.chat.type != enums.ChatType.PRIVATE:
        await message.reply_text("Please use /bsetting in private chat with the bot.", parse_mode=PM)
        return
    callback.WAIT.pop(user.id, None)
    await callback.show_bs_menu(bot, message.chat.id)


# ---------------------------------------------------------------------------
# Value checks
# ---------------------------------------------------------------------------

def _parse_chat(text):
    text = (text or "").strip()
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if text.startswith("https://t.me/"):
        text = "@" + text.rsplit("/", 1)[-1]
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,}", text):
        return text if text.startswith("@") else "@" + text
    return None


async def _check_log_channel(bot, text):
    chat_ref = _parse_chat(text)
    if chat_ref is None:
        return None, "This is not a valid channel id or username."
    try:
        chat = await bot.get_chat(chat_ref)
        test = await bot.send_message(chat.id, "Log channel test. This message will be deleted.", parse_mode=PM)
        try:
            await test.delete()
        except RPCError:
            pass
    except RPCError as exc:
        return None, ("The bot cannot post in this channel (" + type(exc).__name__ + "). "
                      "Add the bot as admin with permission to post messages.")
    return chat.id, "Log Channel saved."


async def _check_force_sub(bot, text):
    chat_ref = _parse_chat(text)
    if chat_ref is None:
        return None, "This is not a valid channel id or username."
    try:
        chat = await bot.get_chat(chat_ref)
        member = await bot.get_chat_member(chat.id, "me")
    except RPCError as exc:
        return None, ("The bot cannot open this channel (" + type(exc).__name__ + "). "
                      "Add the bot as admin there first.")
    if member.status not in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER):
        return None, "The bot is not admin in this channel. Make it admin and try again."
    return chat.id, "Force Sub Channel saved."


def _check_diskwala(text):
    value = (text or "").strip()
    if len(value) < 8 or " " in value:
        return None, "This does not look like a valid API key."
    return value, "Diskwala API key saved."


async def _read_cookie_file(bot, message):
    doc = message.document
    name = (doc.file_name or "").lower()
    if not name.endswith(".txt"):
        return None, "Please send a .txt file (cookies.txt)."
    if (doc.file_size or 0) > MAX_COOKIE_FILE:
        return None, "This file is too big for a cookie file."
    path = toolkits.new_temp_path("cookie_" + str(message.id), "cookies.txt")
    try:
        saved = await bot.download_media(message, file_name=path)
        if not saved or not os.path.isfile(saved):
            return None, "Could not read the file."
        with open(saved, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read(), ""
    except (RPCError, OSError) as exc:
        return None, "Could not read the file (" + type(exc).__name__ + ")."
    finally:
        toolkits.remove_file(path)


async def _check_terabox(bot, message):
    if message.document:
        raw, error = await _read_cookie_file(bot, message)
        if raw is None:
            return None, error
    else:
        raw = message.text or ""
    cookie = resolver.parse_cookie_text(raw)
    if not cookie:
        return None, "No ndus value found. Send the ndus value, ndus=VALUE, or a cookies.txt file."
    ok, info = await resolver.check_terabox_cookie(cookie)
    if not ok:
        return None, info + " Nothing was saved."
    return cookie, "Terabox cookie saved. " + info


def _check_session(text):
    value = (text or "").strip()
    if len(value) < MIN_SESSION_LEN or " " in value:
        return None, "This does not look like a valid Pyrogram string session."
    return value, "String Session saved."


# ---------------------------------------------------------------------------
# Admin input
# ---------------------------------------------------------------------------

@Client.on_message(
    filters.private & filters.incoming & waiting_filter
    & (filters.text | filters.document) & ~filters.command(COMMANDS),
    group=-1,
)
async def bsetting_input(bot, message):
    user_id = message.from_user.id
    entry = callback.wait_active(user_id)
    if entry is None:
        return
    code = entry["code"]
    key, label, _ = callback.KEYS[code]

    try:
        if code == "tb":
            value, note = await _check_terabox(bot, message)
        elif message.document:
            value, note = None, "Please send this value as text."
        elif code == "log":
            value, note = await _check_log_channel(bot, message.text)
        elif code == "fsub":
            value, note = await _check_force_sub(bot, message.text)
        elif code == "dw":
            value, note = _check_diskwala(message.text)
        elif code == "ss":
            value, note = _check_session(message.text)
        else:
            value, note = None, "Unknown option."

        if value is not None:
            await dbmain.set_bot_setting(key, value)
            callback.WAIT.pop(user_id, None)
            if code == "ss":
                running = await core_client.restart_user()
                if not running:
                    note += " But the user client could not start. Normal mode is used."
                elif core_client.state.get("premium"):
                    note += " The account is Premium."
                    if not await dbmain.get_bot_setting("log_channel"):
                        note += " Set a Log Channel to turn on Premium mode (4000 MiB)."
                    else:
                        note += " Make sure this account is a member of the Log Channel."
                else:
                    note += " The account is not Premium, so normal mode (2000 MiB) is used."
        else:
            note = label + " was not saved. " + note + " Tap Set again to retry."
            callback.WAIT.pop(user_id, None)
    except Exception as exc:
        log.warning("Saving %s failed: %s", label, type(exc).__name__)
        callback.WAIT.pop(user_id, None)
        note = label + " was not saved because of an error. Please try again."
    finally:
        try:
            await message.delete()
        except RPCError:
            pass

    await callback.show_bs_menu(bot, entry["chat_id"], entry["menu_id"], note=note)
    message.stop_propagation()
