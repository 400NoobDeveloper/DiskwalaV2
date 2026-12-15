"""
handlers/callback.py

Button callbacks:
  fs:retry          - force-sub "I joined, try again"
  cx:<job_id>       - cancel button on the status message
  st:<page>         - /settings help pages
  bs:...            - /bsetting admin menu (admin only)
The /usettings buttons (us:...) are handled in plugins/usettings.py.

Shared with plugins:
  help_page(page)               -> (text, markup)       used by plugins/settings.py
  WAIT, KEYS, show_bs_menu(...)                          used by plugins/bsetting.py

register(app) is called from bot.py.
"""

import asyncio
import logging
import time

from pyrogram import enums, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.handlers import CallbackQueryHandler
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import client as core_client
from core import dbmain
from handlers import toolkits, uploader

log = logging.getLogger("callback")

PM = enums.ParseMode.DISABLED
WAIT_TIMEOUT = 300          # seconds the bot waits for the admin to send a value

# ---------------------------------------------------------------------------
# /settings help pages
# ---------------------------------------------------------------------------

HELP_PAGES = {
    "main": (
        "Help\n\n"
        "This bot downloads files from Terabox links and direct file links and sends them to you here.\n"
        "Choose a topic below."
    ),
    "use": (
        "How to use\n\n"
        "1. Copy a Terabox link or a direct file link.\n"
        "2. Send it to this bot in private chat.\n"
        "3. Wait. The bot downloads each file and sends it here.\n\n"
        "Folders are sent file by file. You can stop with the Cancel button.\n"
        "Use /usettings to change speed, video type and thumbnail quality."
    ),
    "links": (
        "Supported links\n\n"
        "Terabox: terabox.com, teraboxapp.com, 1024terabox.com, 1024tera.com, "
        "terabox.app, nephobox.com, teraboxlink.com\n"
        "Direct links: any public http or https link that opens the file itself "
        "(not a web page). Private and internal addresses are blocked.\n"
        "Diskwala: files are downloaded only inside the Diskwala app. If you send a Diskwala link, "
        "the bot shows the file details and tells you to open it in the app.\n\n"
        "Terabox single files and folders (with subfolders) work."
    ),
    "types": (
        "File types\n\n"
        "Video (mp4, mkv, mov, webm, avi, ts, flv, 3gp, m4v): sent as video, or as document if you choose.\n"
        "Audio (mp3, m4a, aac, flac, wav, ogg, opus): sent as audio.\n"
        "Image (jpg, jpeg, png, webp): sent as photo. Big images are sent as document.\n"
        "Everything else: sent as document with the original name."
    ),
    "limits": (
        "Size limits\n\n"
        "Normal mode: up to 2000 MiB per file.\n"
        "Premium mode (if the admin set it up): up to 4000 MiB per file.\n\n"
        "Bigger files are split into parts named file.ext.001, file.ext.002 and so on. "
        "The bot tells you how to join them after the last part."
    ),
}


def _help_markup(page):
    if page == "main":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("How to use", callback_data="st:use"),
             InlineKeyboardButton("Links", callback_data="st:links")],
            [InlineKeyboardButton("File types", callback_data="st:types"),
             InlineKeyboardButton("Size limits", callback_data="st:limits")],
            [InlineKeyboardButton("Close", callback_data="st:close")],
        ])
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="st:main")]])


def help_page(page="main"):
    page = page if page in HELP_PAGES else "main"
    return HELP_PAGES[page], _help_markup(page)


# ---------------------------------------------------------------------------
# /bsetting menu (state shared with plugins/bsetting.py)
# ---------------------------------------------------------------------------

# short code -> (database key, label, is_secret)
KEYS = {
    "log": ("log_channel", "Log Channel", False),
    "fsub": ("force_sub_channel", "Force Sub Channel", False),
    "dw": ("diskwala_api", "Diskwala API key", True),
    "tb": ("terabox_cookie", "Terabox cookie", True),
    "ss": ("string_session", "String Session", True),
}

PROMPTS = {
    "log": "Send the Log Channel id (like -1001234567890) or @username. The bot must be able to post there.",
    "fsub": "Send the Force Sub Channel id (like -1001234567890) or @username. The bot must be admin there.",
    "dw": "Send the Diskwala API key. Your message will be deleted after saving.",
    "tb": ("Send the Terabox cookie. You can send the ndus value, text like ndus=VALUE, "
           "or a cookies.txt file as a document. Your message will be deleted after saving."),
    "ss": ("Send the Pyrogram string session of a Premium account. "
           "Your message will be deleted after saving."),
}

# admin user id -> {"code": str, "chat_id": int, "menu_id": int, "since": float}
WAIT = {}


def wait_active(user_id):
    entry = WAIT.get(int(user_id))
    if not entry:
        return None
    if time.time() - entry["since"] > WAIT_TIMEOUT:
        WAIT.pop(int(user_id), None)
        return None
    return entry


def _show_value(code, value):
    if not value:
        return "not set"
    _, _, secret = KEYS[code]
    return toolkits.mask_secret(value) if secret else str(value)


async def bs_menu():
    lines = ["Bot settings", ""]
    rows = []
    for code, (key, label, _) in KEYS.items():
        value = await dbmain.get_bot_setting(key)
        lines.append(label + ": " + _show_value(code, value))
        row = [InlineKeyboardButton(("Change " if value else "Set ") + label,
                                    callback_data="bs:set:" + code)]
        if value:
            row.append(InlineKeyboardButton("Remove", callback_data="bs:rm:" + code))
        rows.append(row)

    lim, premium = await core_client.get_limit()
    lines.append("")
    lines.append("Mode: " + ("Premium (4000 MiB)" if premium else "Normal (2000 MiB)"))
    if not toolkits.has_ffmpeg():
        lines.append("ffmpeg: not found (HD and 4K previews are off)")
    rows.append([InlineKeyboardButton("Close", callback_data="bs:close")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def show_bs_menu(bot, chat_id, message_id=None, note=""):
    """Edit the menu in place if message_id is given, else send a new one."""
    text, markup = await bs_menu()
    if note:
        text = note + "\n\n" + text
    if message_id:
        try:
            await bot.edit_message_text(chat_id, message_id, text, reply_markup=markup, parse_mode=PM)
            return message_id
        except MessageNotModified:
            return message_id
        except RPCError:
            pass
    msg = await bot.send_message(chat_id, text, reply_markup=markup, parse_mode=PM)
    return msg.id


async def _edit(query, text, markup=None):
    try:
        await query.message.edit_text(text, reply_markup=markup, parse_mode=PM)
    except MessageNotModified:
        pass
    except RPCError as exc:
        log.info("Edit failed: %s", type(exc).__name__)


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

async def _on_force_sub(bot, query):
    user = query.from_user
    if not await uploader.is_member(bot, user.id):
        await query.answer("You have not joined yet. Please join first.", show_alert=True)
        return
    url = uploader.take_pending(user.id)
    if not url:
        await query.answer()
        await _edit(query, "Thank you for joining. Please send your link again.")
        return
    await query.answer("Thank you. Starting now.")
    try:
        await query.message.delete()
    except RPCError:
        pass
    asyncio.create_task(uploader.run_job(bot, user, query.message.chat.id, url))


async def _on_cancel(bot, query, job_id):
    if uploader.cancel_job(job_id, query.from_user.id):
        await query.answer("Cancelling. Please wait.")
    else:
        await query.answer("This task is already finished or not yours.", show_alert=True)


async def _on_help(bot, query, page):
    if page == "close":
        await query.answer()
        try:
            await query.message.delete()
        except RPCError:
            pass
        return
    text, markup = help_page(page)
    await query.answer()
    await _edit(query, text, markup)


async def _on_bsetting(bot, query, parts):
    user_id = query.from_user.id
    if not toolkits.is_admin(user_id):
        await query.answer("Admin only.", show_alert=True)
        return
    action = parts[1] if len(parts) > 1 else "menu"
    code = parts[2] if len(parts) > 2 else ""
    chat_id = query.message.chat.id

    if action == "close":
        WAIT.pop(user_id, None)
        await query.answer()
        try:
            await query.message.delete()
        except RPCError:
            pass
        return

    if action == "menu":
        WAIT.pop(user_id, None)
        await query.answer()
        await show_bs_menu(bot, chat_id, query.message.id)
        return

    if code not in KEYS:
        await query.answer("Unknown option.", show_alert=True)
        return
    key, label, _ = KEYS[code]

    if action == "set":
        WAIT[user_id] = {"code": code, "chat_id": chat_id,
                         "menu_id": query.message.id, "since": time.time()}
        await query.answer()
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="bs:menu")]])
        await _edit(query, label + "\n\n" + PROMPTS[code] + "\n\nYou have 5 minutes.", markup)
        return

    if action == "rm":
        WAIT.pop(user_id, None)
        await dbmain.delete_bot_setting(key)
        if code == "ss":
            await core_client.stop_user()
        await query.answer(label + " removed.")
        await show_bs_menu(bot, chat_id, query.message.id, note=label + " removed.")
        return

    await query.answer("Unknown option.", show_alert=True)


async def on_callback(bot, query):
    data = query.data or ""
    parts = data.split(":")
    prefix = parts[0]
    try:
        if prefix == "fs":
            await _on_force_sub(bot, query)
        elif prefix == "cx" and len(parts) > 1:
            await _on_cancel(bot, query, parts[1])
        elif prefix == "st" and len(parts) > 1:
            await _on_help(bot, query, parts[1])
        elif prefix == "bs":
            await _on_bsetting(bot, query, parts)
        else:
            await query.answer()
    except RPCError as exc:
        log.warning("Callback error: %s", type(exc).__name__)
        try:
            await query.answer("Something went wrong. Please try again.")
        except RPCError:
            pass


def register(app):
    app.add_handler(CallbackQueryHandler(on_callback, filters.regex(r"^(fs|cx|st|bs):")), group=0)
