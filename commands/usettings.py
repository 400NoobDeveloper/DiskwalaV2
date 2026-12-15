"""
plugins/usettings.py

/usettings for all users, private chat only.
One message with inline buttons, edited in place when tapped.
Saved per Telegram user id. Defaults apply when nothing is saved.

Callback data (handled only here, regex "^us:"):
  us:speed:normal | us:speed:fast | us:speed:max
  us:vid:video    | us:vid:doc
  us:thumb:normal | us:thumb:hd   | us:thumb:4k
  us:close
"""

import logging

from pyrogram import Client, enums, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import dbmain

log = logging.getLogger("usettings")

PM = enums.ParseMode.DISABLED

SPEED_OPTIONS = (("normal", "Normal"), ("fast", "Fast"), ("max", "Max"))
VIDEO_OPTIONS = (("video", "Video"), ("doc", "Document"))
THUMB_OPTIONS = (("normal", "Normal"), ("hd", "HD"), ("4k", "4K"))


def _mark(label, selected):
    return ("[x] " + label) if selected else label


def _menu(settings):
    speed = settings["speed_mode"]
    vid = "doc" if settings["video_as_document"] else "video"
    thumb = settings["thumb_quality"]

    text = (
        "Your settings\n\n"
        "1. Download speed\n"
        "Normal = 1 connection, Fast = 8 connections, Max = 16 connections.\n"
        "Max can be blocked by some sites. Use Fast if downloads fail.\n\n"
        "2. Send video as\n"
        "Video can be played in Telegram. Document keeps the file as it is.\n\n"
        "3. Thumbnail quality\n"
        "HD and 4K need ffmpeg on the server and send an extra preview image."
    )

    rows = [
        [InlineKeyboardButton("Download speed", callback_data="us:none")],
        [InlineKeyboardButton(_mark(label, speed == key), callback_data="us:speed:" + key)
         for key, label in SPEED_OPTIONS],
        [InlineKeyboardButton("Send video as", callback_data="us:none")],
        [InlineKeyboardButton(_mark(label, vid == key), callback_data="us:vid:" + key)
         for key, label in VIDEO_OPTIONS],
        [InlineKeyboardButton("Thumbnail quality", callback_data="us:none")],
        [InlineKeyboardButton(_mark(label, thumb == key), callback_data="us:thumb:" + key)
         for key, label in THUMB_OPTIONS],
        [InlineKeyboardButton("Close", callback_data="us:close")],
    ]
    return text, InlineKeyboardMarkup(rows)


@Client.on_message(filters.command("usettings") & filters.incoming, group=0)
async def usettings_cmd(bot, message):
    if message.chat.type != enums.ChatType.PRIVATE:
        try:
            await message.reply_text("Please use /usettings in private chat with the bot.", parse_mode=PM)
        except RPCError:
            pass
        return
    user = message.from_user
    if user is None:
        return
    try:
        await dbmain.add_user(user.id, user.first_name or "")
        settings = await dbmain.get_user_settings(user.id)
    except Exception as exc:
        log.warning("Settings load failed: %s", type(exc).__name__)
        await message.reply_text("Could not load your settings. Please try again later.", parse_mode=PM)
        return
    text, markup = _menu(settings)
    await message.reply_text(text, reply_markup=markup, parse_mode=PM)


@Client.on_callback_query(filters.regex(r"^us:"), group=0)
async def usettings_cb(bot, query):
    parts = (query.data or "").split(":")
    user_id = query.from_user.id

    if len(parts) < 2 or parts[1] == "none":
        await query.answer()
        return

    if parts[1] == "close":
        await query.answer()
        try:
            await query.message.delete()
        except RPCError:
            pass
        return

    if len(parts) != 3:
        await query.answer("Unknown option.", show_alert=True)
        return

    group, value = parts[1], parts[2]
    try:
        if group == "speed" and value in ("normal", "fast", "max"):
            await dbmain.set_user_setting(user_id, "speed_mode", value)
        elif group == "vid" and value in ("video", "doc"):
            await dbmain.set_user_setting(user_id, "video_as_document", value == "doc")
        elif group == "thumb" and value in ("normal", "hd", "4k"):
            await dbmain.set_user_setting(user_id, "thumb_quality", value)
        else:
            await query.answer("Unknown option.", show_alert=True)
            return
        settings = await dbmain.get_user_settings(user_id)
    except Exception as exc:
        log.warning("Settings save failed: %s", type(exc).__name__)
        await query.answer("Could not save. Please try again.", show_alert=True)
        return

    await query.answer("Saved.")
    text, markup = _menu(settings)
    try:
        await query.message.edit_text(text, reply_markup=markup, parse_mode=PM)
    except MessageNotModified:
        pass
    except RPCError as exc:
        log.info("Menu edit failed: %s", type(exc).__name__)
