"""
controls/usettings.py

Private-chat user settings.

Supported settings:
    Download speed:
        Normal = 1 connection.
        Fast   = 8 connections.
        Max    = 16 connections.

    Video delivery:
        Video.
        Document.

    Thumbnail quality:
        Normal.
        HD.
        4K.

All preferences are stored per Telegram user in MongoDB.

Callback prefix:
    us:
"""

import logging

from pyrogram import Client, enums, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from core import dbmain


log = logging.getLogger("usettings")

PM = enums.ParseMode.DISABLED


SPEED_OPTIONS = (
    ("normal", "Normal"),
    ("fast", "Fast"),
    ("max", "Max"),
)


VIDEO_OPTIONS = (
    ("video", "Video"),
    ("doc", "Document"),
)


THUMB_OPTIONS = (
    ("normal", "Normal"),
    ("hd", "HD"),
    ("4k", "4K"),
)


SPEED_LABELS = {
    "normal": "Normal — 1 connection",
    "fast": "Fast — 8 connections",
    "max": "Max — 16 connections",
}


THUMB_LABELS = {
    "normal": "Normal",
    "hd": "HD",
    "4k": "4K",
}


def _mark(label, selected):
    """
    Mark the currently selected setting.
    """

    if selected:
        return "✅ " + label

    return label


def _menu(settings):
    """
    Build the private user-settings message and keyboard.
    """

    speed = settings.get(
        "speed_mode",
        "max",
    )

    if speed not in SPEED_LABELS:
        speed = "max"

    video = (
        "doc"
        if settings.get("video_as_document", False)
        else "video"
    )

    thumb = settings.get(
        "thumb_quality",
        "normal",
    )

    if thumb not in THUMB_LABELS:
        thumb = "normal"

    video_label = (
        "Document"
        if video == "doc"
        else "Video"
    )

    text = (
        "⚙️ Your settings\n\n"

        "🚀 Download speed\n"
        f"Selected: {SPEED_LABELS[speed]}\n\n"

        "Normal: 1 connection\n"
        "Fast: up to 8 connections\n"
        "Max: up to 16 connections (default)\n\n"

        "The bot may reduce connections automatically "
        "if the download server limits requests.\n\n"

        "🎬 Send video as\n"
        f"Selected: {video_label}\n\n"

        "Video: play compatible videos in Telegram.\n"
        "Document: receive the video as a file.\n\n"

        "🖼 Thumbnail quality\n"
        f"Selected: {THUMB_LABELS[thumb]}\n\n"

        "Normal: standard thumbnail.\n"
        "HD: high-resolution preview.\n"
        "4K: larger preview when supported by the source.\n\n"

        "Your preferences are saved automatically."
    )

    rows = [
        [
            InlineKeyboardButton(
                "🚀 Download speed",
                callback_data="us:none",
            )
        ],
        [
            InlineKeyboardButton(
                _mark(label, speed == key),
                callback_data="us:speed:" + key,
            )
            for key, label in SPEED_OPTIONS
        ],
        [
            InlineKeyboardButton(
                "🎬 Send video as",
                callback_data="us:none",
            )
        ],
        [
            InlineKeyboardButton(
                _mark(label, video == key),
                callback_data="us:vid:" + key,
            )
            for key, label in VIDEO_OPTIONS
        ],
        [
            InlineKeyboardButton(
                "🖼 Thumbnail quality",
                callback_data="us:none",
            )
        ],
        [
            InlineKeyboardButton(
                _mark(label, thumb == key),
                callback_data="us:thumb:" + key,
            )
            for key, label in THUMB_OPTIONS
        ],
        [
            InlineKeyboardButton(
                "❌ Close",
                callback_data="us:close",
            )
        ],
    ]

    return text, InlineKeyboardMarkup(rows)


async def _answer(
    query,
    text=None,
    show_alert=False,
):
    """
    Answer a callback without failing the settings operation
    if Telegram has already expired the callback query.
    """

    try:
        await query.answer(
            text=text,
            show_alert=show_alert,
        )

    except RPCError as exc:
        log.info(
            "Settings callback answer failed: %s",
            type(exc).__name__,
        )


@Client.on_message(
    filters.command("usettings")
    & filters.incoming,
    group=0,
)
async def usettings_cmd(bot, message):
    """
    Open the private user-settings menu.
    """

    if message.chat.type != enums.ChatType.PRIVATE:
        try:
            await message.reply_text(
                "Please use /usettings in private chat "
                "with the bot.",
                parse_mode=PM,
            )

        except RPCError:
            pass

        return

    user = message.from_user

    if user is None:
        return

    try:
        await dbmain.add_user(
            user.id,
            user.first_name or "",
        )

        settings = await dbmain.get_user_settings(
            user.id
        )

    except Exception as exc:
        log.warning(
            "User settings load failed: %s",
            type(exc).__name__,
        )

        try:
            await message.reply_text(
                "Could not load your settings.\n"
                "Please try again later.",
                parse_mode=PM,
            )

        except RPCError:
            pass

        return

    text, markup = _menu(settings)

    try:
        await message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=PM,
        )

    except RPCError as exc:
        log.warning(
            "User settings menu failed: %s",
            type(exc).__name__,
        )


@Client.on_callback_query(
    filters.regex(r"^us:"),
    group=0,
)
async def usettings_cb(bot, query):
    """
    Handle private user-settings buttons.
    """

    message = query.message
    user = query.from_user

    if message is None or user is None:
        await _answer(
            query,
            "This settings menu is unavailable.",
            show_alert=True,
        )

        return

    if message.chat.type != enums.ChatType.PRIVATE:
        await _answer(
            query,
            "Please use /usettings in private chat.",
            show_alert=True,
        )

        return

    if message.chat.id != user.id:
        await _answer(
            query,
            "This settings menu belongs to another user.",
            show_alert=True,
        )

        return

    data = query.data or ""

    parts = data.split(":")

    if len(parts) < 2:
        await _answer(query)
        return

    action = parts[1]

    if action == "none":
        await _answer(query)
        return

    if action == "close":
        await _answer(query)

        try:
            await message.delete()

        except RPCError:
            pass

        return

    if len(parts) != 3:
        await _answer(
            query,
            "Unknown setting.",
            show_alert=True,
        )

        return

    value = parts[2]

    if action == "speed":
        if value not in SPEED_LABELS:
            await _answer(
                query,
                "Invalid download speed.",
                show_alert=True,
            )

            return

        setting_key = "speed_mode"
        setting_value = value

        confirmation = (
            "Download speed: " + SPEED_LABELS[value]
        )

    elif action == "vid":
        if value not in ("video", "doc"):
            await _answer(
                query,
                "Invalid video setting.",
                show_alert=True,
            )

            return

        setting_key = "video_as_document"
        setting_value = value == "doc"

        confirmation = (
            "Videos will be sent as documents."
            if setting_value
            else "Videos will be sent as videos."
        )

    elif action == "thumb":
        if value not in THUMB_LABELS:
            await _answer(
                query,
                "Invalid thumbnail quality.",
                show_alert=True,
            )

            return

        setting_key = "thumb_quality"
        setting_value = value

        confirmation = (
            "Thumbnail quality: " + THUMB_LABELS[value]
        )

    else:
        await _answer(
            query,
            "Unknown setting.",
            show_alert=True,
        )

        return

    try:
        await dbmain.set_user_setting(
            user.id,
            setting_key,
            setting_value,
        )

        settings = await dbmain.get_user_settings(
            user.id
        )

    except Exception as exc:
        log.warning(
            "User settings save failed: %s",
            type(exc).__name__,
        )

        await _answer(
            query,
            "Could not save your settings. "
            "Please try again.",
            show_alert=True,
        )

        return

    await _answer(
        query,
        confirmation,
    )

    text, markup = _menu(settings)

    try:
        await message.edit_text(
            text,
            reply_markup=markup,
            parse_mode=PM,
        )

    except MessageNotModified:
        pass

    except RPCError as exc:
        log.info(
            "User settings menu update failed: %s",
            type(exc).__name__,
        )
