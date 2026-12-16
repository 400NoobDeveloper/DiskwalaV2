"""
controls/usettings.py

Private-chat /usettings panel.

Panel flow
----------
    /usettings          Main panel: THUMBNAILS, VIDEO / FILES, BACK
    THUMBNAILS          SET THUMBNAIL, VIEW THUMBNAIL, BACK
    SET THUMBNAIL       The next photo the user sends is saved as the
                        custom video thumbnail.
    VIDEO / FILES       Every tap switches between the two.
                        VIDEO: videos are sent as playable videos.
                        FILES: videos are sent as files (documents).
    BACK                Main panel -> /start message.

Storage
-------
    video_as_document   stored with dbmain.set_user_setting
    thumbnail           stored with dbmain.set_thumbnail (Telegram file_id)
    thumbnail file      handlers/uploader.py (thumb_path, store_thumbnail,
                        user_thumbnail)

Callback prefix:
    us:
"""

import logging
import os
import time

from pyrogram import Client, enums, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from core import dbmain

from handlers import callback, uploader


log = logging.getLogger("usettings")

PM = enums.ParseMode.DISABLED

AWAIT_TIMEOUT = 600

SEND_THUMBNAIL_PROMPT = (
    "Send the photo you want to use as your video thumbnail."
)

THUMBNAIL_SAVED = "Thumbnail saved."

THUMBNAIL_FAILED = (
    "Could not save this photo as a thumbnail. "
    "Please send a different photo."
)

NO_THUMBNAIL = "No thumbnail is set."

CURRENT_THUMBNAIL = "Current thumbnail."


# user_id -> time when the user tapped SET THUMBNAIL.
_awaiting = {}

# user_id -> (chat_id, message_id) of the THUMBNAILS panel they opened,
# so its current value can be refreshed after a new thumbnail is saved.
_panels = {}


def _is_awaiting(user_id):
    started = _awaiting.get(user_id)

    if started is None:
        return False

    if time.monotonic() - started > AWAIT_TIMEOUT:
        _awaiting.pop(user_id, None)
        return False

    return True


async def _has_thumbnail(user_id):
    if os.path.isfile(uploader.thumb_path(user_id)):
        return True

    try:
        return bool(
            await dbmain.get_thumbnail(user_id)
        )

    except Exception as exc:
        log.info(
            "Thumbnail lookup failed: %s",
            type(exc).__name__,
        )

        return False


async def _main_panel(user_id):
    """
    Main panel text and keyboard.
    """

    settings = await dbmain.get_user_settings(
        user_id
    )

    as_files = bool(
        settings.get(
            "video_as_document",
            False,
        )
    )

    thumb = (
        "Set"
        if await _has_thumbnail(user_id)
        else "Not set"
    )

    text = (
        "Variable: USER_SETTINGS\n\n"

        "Description: Manage your personal settings "
        "(custom video thumbnail and video delivery) "
        "of this bot from one place.\n\n"

        "Current Value:\n"
        f"Thumbnail: {thumb}\n"
        f"Send as: {'Files' if as_files else 'Video'}\n\n"

        "Tap a button below to configure a setting."
    )

    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "THUMBNAILS",
                    callback_data="us:thumbs",
                )
            ],
            [
                InlineKeyboardButton(
                    "FILES" if as_files else "VIDEO",
                    callback_data="us:vid",
                )
            ],
            [
                InlineKeyboardButton(
                    "BACK",
                    callback_data="us:back",
                )
            ],
        ]
    )

    return text, markup


async def _thumb_panel(user_id):
    """
    Thumbnails panel text and keyboard.
    """

    current = (
        "Set"
        if await _has_thumbnail(user_id)
        else "Not set"
    )

    text = (
        "Variable: THUMBNAIL\n\n"

        "Description: Custom thumbnail used for the videos "
        "this bot sends to you.\n\n"

        f"Current Value: {current}\n\n"

        "Tap a button below to configure this setting."
    )

    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "SET THUMBNAIL",
                    callback_data="us:setthumb",
                )
            ],
            [
                InlineKeyboardButton(
                    "VIEW THUMBNAIL",
                    callback_data="us:viewthumb",
                )
            ],
            [
                InlineKeyboardButton(
                    "BACK",
                    callback_data="us:main",
                )
            ],
        ]
    )

    return text, markup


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


async def _edit(message, text, markup, parse_mode=PM):
    try:
        await message.edit_text(
            text,
            reply_markup=markup,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )

    except MessageNotModified:
        pass

    except RPCError as exc:
        log.info(
            "Settings panel update failed: %s",
            type(exc).__name__,
        )


@Client.on_message(
    filters.command(
        [
            "usettings",
            "usetting",
        ]
    )
    & filters.incoming,
    group=0,
)
async def usettings_cmd(bot, message):
    """
    Open the private user-settings panel.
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

        text, markup = await _main_panel(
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

    try:
        await message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=PM,
        )

    except RPCError as exc:
        log.warning(
            "User settings panel failed: %s",
            type(exc).__name__,
        )


@Client.on_callback_query(
    filters.regex(r"^us:"),
    group=0,
)
async def usettings_cb(bot, query):
    """
    Handle the private user-settings buttons.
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

    parts = (query.data or "").split(":")

    action = parts[1] if len(parts) > 1 else ""

    try:
        if action == "main":
            text, markup = await _main_panel(
                user.id
            )

            await _answer(query)

            await _edit(
                message,
                text,
                markup,
            )

        elif action == "back":
            text, markup = callback.start_page(
                user,
                bot,
            )

            await _answer(query)

            await _edit(
                message,
                text,
                markup,
                callback.START_PARSE,
            )

        elif action == "thumbs":
            _panels[user.id] = (
                message.chat.id,
                message.id,
            )

            text, markup = await _thumb_panel(
                user.id
            )

            await _answer(query)

            await _edit(
                message,
                text,
                markup,
            )

        elif action == "setthumb":
            _awaiting[user.id] = time.monotonic()

            _panels[user.id] = (
                message.chat.id,
                message.id,
            )

            await _answer(query)

            await message.reply_text(
                SEND_THUMBNAIL_PROMPT,
                quote=True,
                parse_mode=PM,
            )

        elif action == "viewthumb":
            await _answer(query)

            path = await uploader.user_thumbnail(
                bot,
                user.id,
            )

            if path:
                await bot.send_photo(
                    message.chat.id,
                    path,
                    caption=CURRENT_THUMBNAIL,
                )

            else:
                await message.reply_text(
                    NO_THUMBNAIL,
                    quote=True,
                    parse_mode=PM,
                )

        elif action == "vid":
            settings = await dbmain.get_user_settings(
                user.id
            )

            as_files = not bool(
                settings.get(
                    "video_as_document",
                    False,
                )
            )

            await dbmain.set_user_setting(
                user.id,
                "video_as_document",
                as_files,
            )

            text, markup = await _main_panel(
                user.id
            )

            await _answer(
                query,
                (
                    "Videos will be sent as files."
                    if as_files
                    else "Videos will be sent as videos."
                ),
            )

            await _edit(
                message,
                text,
                markup,
            )

        else:
            await _answer(query)

    except RPCError as exc:
        log.info(
            "Settings button failed: %s",
            type(exc).__name__,
        )

    except Exception as exc:
        log.warning(
            "Settings button error: %s",
            type(exc).__name__,
        )

        await _answer(
            query,
            "Could not save your settings. "
            "Please try again.",
            show_alert=True,
        )


@Client.on_message(
    filters.photo
    & filters.private
    & filters.incoming,
    group=0,
)
async def usettings_photo(bot, message):
    """
    Save the next photo as the thumbnail after SET THUMBNAIL.
    """

    user = message.from_user

    if user is None or not _is_awaiting(user.id):
        return

    _awaiting.pop(user.id, None)

    path = await uploader.store_thumbnail(
        bot,
        message,
        user.id,
    )

    if not path:
        try:
            await message.reply_text(
                THUMBNAIL_FAILED,
                quote=True,
                parse_mode=PM,
            )

        except RPCError:
            pass

        return

    try:
        await dbmain.set_thumbnail(
            user.id,
            message.photo.file_id,
        )

    except Exception as exc:
        log.warning(
            "Thumbnail save failed: %s",
            type(exc).__name__,
        )

    try:
        await message.reply_text(
            THUMBNAIL_SAVED,
            quote=True,
            parse_mode=PM,
        )

    except RPCError:
        pass

    # Refresh the Thumbnails panel the user came from, if it is still there.
    panel = _panels.get(user.id)

    if panel:
        try:
            text, markup = await _thumb_panel(
                user.id
            )

            await bot.edit_message_text(
                panel[0],
                panel[1],
                text,
                reply_markup=markup,
                parse_mode=PM,
            )

        except Exception:
            pass
