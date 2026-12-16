"""
handlers/callback.py

Inline callback handlers.

Prefixes:
    fs:    Force-subscription retry.
    cx:    Download or upload cancellation.
    st:    General help pages.
    bs:    Admin bot settings.

The us: prefix is handled by controls/usettings.py.

Public interfaces:
    register(app)
    help_page(page)
    start_page(user, bot)
    START_PARSE
    wait_active(user_id)
    bs_menu()
    show_bs_menu(bot, chat_id, message_id=None, note="")
    WAIT
    KEYS
    ADMIN_LOCK
"""

import asyncio
import html
import logging
import time

from pyrogram import enums, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.handlers import CallbackQueryHandler
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from core import client as core_client
from core import dbmain

from handlers import toolkits, uploader


log = logging.getLogger("callback")

PM = enums.ParseMode.DISABLED

# Optional: link of your news channel, for example "https://t.me/yourchannel".
# Leave it empty to hide the news channel line in /start.
NEWS_CHANNEL = ""

# /start text uses HTML so that the news channel can be a link.
START_PARSE = enums.ParseMode.HTML

WAIT_TIMEOUT = 300

ADMIN_LOCK = asyncio.Lock()

WAIT = {}

_BACKGROUND_JOBS = set()


HELP_PAGES = {
    "main": (
        "📥 Terabox & Diskwala Downloader\n\n"
        "Send a Terabox or Diskwala share link in private chat "
        "to download its files directly to Telegram.\n\n"
        "Supported content:\n"
        "• Single files\n"
        "• Folders and subfolders\n"
        "• Videos, audio and images\n"
        "• Documents and archives\n"
        "• Other file types\n\n"
        "Send multiple links in one message to process them "
        "one after another.\n\n"
        "Upload limits:\n"
        "• Normal: 2000 MiB per part\n"
        "• Premium: 4000 MiB per part\n"
        "• Larger files: automatic splitting\n\n"
        "Use /usettings to set a custom video thumbnail "
        "and choose whether videos are sent as videos "
        "or files.\n\n"
        "Choose a help topic below."
    ),

    "use": (
        "📖 How to use\n\n"
        "1. Copy a Terabox or Diskwala share link.\n"
        "2. Send it to the bot in private chat.\n"
        "3. Wait while the bot checks the link.\n"
        "4. Follow the download and upload progress.\n"
        "5. Receive your files in this chat.\n\n"
        "You can send multiple links in one message. "
        "The bot processes them sequentially.\n\n"
        "Folder files are delivered one at a time, "
        "including files inside supported subfolders.\n\n"
        "Only one active job is allowed per user.\n\n"
        "Tap Cancel on the progress message to stop a job.\n\n"
        "Use /usettings to configure your preferences."
    ),

    "links": (
        "🔗 Supported links\n\n"
        "Terabox:\n"
        "• terabox.com\n"
        "• teraboxapp.com\n"
        "• 1024terabox.com\n"
        "• 1024tera.com\n"
        "• terabox.app\n"
        "• nephobox.com\n"
        "• teraboxlink.com\n"
        "• Compatible Terabox share-link mirrors\n\n"
        "Diskwala:\n"
        "• diskwala.com\n"
        "• diskwala.net\n"
        "• filecrush.com\n"
        "• filecrush.net\n"
        "• filesadda.com\n"
        "• filesadda.net\n\n"
        "Single-file and folder share links are supported "
        "when the files are available for download.\n\n"
        "Public direct HTTP and HTTPS file links are also "
        "supported when they point to a downloadable file.\n\n"
        "Private network and internal server addresses "
        "are not allowed.\n\n"
        "The bot downloads files from the source and "
        "delivers them to Telegram. It does not upload "
        "files to Terabox or Diskwala."
    ),

    "types": (
        "📁 Supported file types\n\n"
        "All downloadable file types are supported.\n\n"
        "🎬 Video\n"
        "MP4, MKV, MOV, AVI, WEBM, FLV, TS, M4V, "
        "3GP and other compatible video formats.\n\n"
        "Videos can be sent as playable videos or "
        "documents according to /usettings.\n\n"
        "🎵 Audio\n"
        "MP3, M4A, AAC, WAV, FLAC, OGG, OPUS "
        "and other audio formats.\n\n"
        "🖼 Images\n"
        "JPG, JPEG, PNG, WEBP and other image formats.\n"
        "Images that cannot be sent as photos are "
        "delivered as documents.\n\n"
        "📄 Documents\n"
        "PDF, TXT, DOC, DOCX, XLS, XLSX, PPT, PPTX "
        "and other document formats.\n\n"
        "📦 Archives\n"
        "ZIP, RAR, 7Z, TAR, GZ, ISO and other archives.\n\n"
        "Other formats or unsupported Telegram media "
        "formats are delivered as documents."
    ),

    "limits": (
        "📏 File size limits\n\n"
        "Normal mode\n"
        "Files up to 2000 MiB are uploaded by the bot.\n"
        "Larger files are divided into parts of "
        "up to 2000 MiB each.\n\n"
        "Premium mode\n"
        "Files up to 2000 MiB are uploaded by the bot.\n"
        "Files above 2000 MiB and up to 4000 MiB "
        "are uploaded through the configured Premium "
        "account and delivered to your private chat.\n\n"
        "Files above 4000 MiB are divided into parts "
        "of up to 4000 MiB each.\n\n"
        "Example split files:\n"
        "movie.mkv.001\n"
        "movie.mkv.002\n"
        "movie.mkv.003\n\n"
        "Download every part before joining the file.\n\n"
        "Premium mode is available only when the admin "
        "has configured a working Premium account "
        "and Log Channel.\n\n"
        "Downloads also require sufficient temporary "
        "storage on the bot server."
    ),
}


def _help_markup(page):
    """
    Create the general help navigation keyboard.
    """

    if page == "main":
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📖 How to use",
                        callback_data="st:use",
                    ),
                    InlineKeyboardButton(
                        "🔗 Links",
                        callback_data="st:links",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "📁 File types",
                        callback_data="st:types",
                    ),
                    InlineKeyboardButton(
                        "📏 Size limits",
                        callback_data="st:limits",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "❌ Close",
                        callback_data="st:close",
                    ),
                ],
            ]
        )

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "⬅️ Back",
                    callback_data="st:main",
                ),
                InlineKeyboardButton(
                    "❌ Close",
                    callback_data="st:close",
                ),
            ],
        ]
    )


def help_page(page="main"):
    """
    Return the help text and corresponding inline keyboard.
    """

    if page not in HELP_PAGES:
        page = "main"

    return (
        HELP_PAGES[page],
        _help_markup(page),
    )


def start_page(user, bot=None):
    """
    Return the /start text and keyboard (parse with START_PARSE).

    The User Setting button opens the /usettings panel (us:main).
    """

    name = html.escape(
        str(getattr(user, "first_name", "") or "there")
    )

    me = getattr(bot, "me", None)

    bot_name = html.escape(
        str(getattr(me, "first_name", "") or "your downloader bot")
    )

    text = (
        f"Hey {name}! I'm {bot_name} - I'm here to help you "
        "download Terabox and Diskwala files - just send me "
        "a link! Use /settings to find out how to use me to "
        "my full potential."
    )

    if NEWS_CHANNEL:
        text += (
            "\n\nJoin my "
            f'<a href="{html.escape(NEWS_CHANNEL, quote=True)}">'
            "news channel</a> to get information on all the "
            "latest updates."
        )

    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "User Setting",
                    callback_data="us:main",
                )
            ],
        ]
    )

    return text, markup


KEYS = {
    "log": (
        "log_channel",
        "Log Channel",
        False,
    ),

    "fsub": (
        "force_sub_channel",
        "Force Sub Channel",
        False,
    ),

    "dw": (
        "diskwala_api",
        "Diskwala API key",
        True,
    ),

    "tb": (
        "terabox_cookie",
        "Terabox ndus cookie",
        True,
    ),

    "ss": (
        "string_session",
        "String Session",
        True,
    ),
}


PROMPTS = {
    "log": (
        "Send the Log Channel ID or username.\n\n"
        "Examples:\n"
        "-1001234567890\n"
        "@yourchannel\n\n"
        "The bot must have permission to post messages.\n\n"
        "For Premium uploads, the configured user "
        "account must also be able to post there."
    ),

    "fsub": (
        "Send the Force Sub Channel ID or username.\n\n"
        "Examples:\n"
        "-1001234567890\n"
        "@yourchannel\n\n"
        "The bot must be an administrator in this channel."
    ),

    "dw": (
        "Send your Diskwala API key as plain text.\n\n"
        "The key is stored in MongoDB and displayed "
        "only as a masked value.\n\n"
        "Diskwala downloads use the browser resolver "
        "and do not require this key.\n\n"
        "Only a nonempty value is required."
    ),

    "tb": (
        "Send your Terabox ndus cookie.\n\n"
        "Accepted formats:\n"
        "• Raw ndus value\n"
        "• ndus=VALUE\n"
        "• Cookie header containing ndus\n"
        "• cookies.txt document\n"
        "• Plain text cookie file\n\n"
        "Only the ndus value will be stored.\n"
        "The cookie will be verified before replacing "
        "the saved credential.\n\n"
        "No username, password or additional cookie is required."
    ),

    "ss": (
        "Send a valid Pyrogram string session generated "
        "from your Telegram user account.\n\n"
        "A Premium account and a configured Log Channel "
        "are required for uploads above 2000 MiB "
        "without splitting.\n\n"
        "The session will be stored in MongoDB "
        "and displayed only as a masked value."
    ),
}


def wait_active(user_id):
    """
    Return an active admin prompt, removing expired entries.
    """

    user_id = int(user_id)

    entry = WAIT.get(user_id)

    if not entry:
        return None

    started = entry.get("since", 0)

    if time.monotonic() - started > WAIT_TIMEOUT:
        WAIT.pop(user_id, None)

        return None

    return entry


def _show_value(code, value):
    """
    Return a safe display value.

    No characters from a stored secret are shown.
    """

    if value is None or value == "":
        return "Not set"

    _, _, secret = KEYS[code]

    if secret:
        return "••••••••••••"

    return str(value)


async def bs_menu():
    """
    Build the admin bot-settings menu.
    """

    lines = [
        "⚙️ Bot settings",
        "",
    ]

    rows = []

    for code, setting in KEYS.items():
        key, label, _ = setting

        value = await dbmain.get_bot_setting(key)

        configured = (
            value is not None
            and value != ""
        )

        display = _show_value(
            code,
            value,
        )

        lines.append(
            label + ": " + display
        )

        action = "Change " if configured else "Set "

        row = [
            InlineKeyboardButton(
                action + label,
                callback_data="bs:set:" + code,
            ),
        ]

        if configured:
            row.append(
                InlineKeyboardButton(
                    "Remove",
                    callback_data="bs:rm:" + code,
                )
            )

        rows.append(row)

    _, premium = await core_client.get_limit()

    lines.append("")

    if premium:
        lines.append(
            "Upload mode: Premium (4000 MiB)"
        )

    else:
        lines.append(
            "Upload mode: Normal (2000 MiB)"
        )

    if not toolkits.has_ffmpeg():
        lines.append(
            "FFmpeg unavailable: enhanced previews are disabled."
        )

    lines.append("")

    lines.append(
        "Diskwala downloads do not require an API key."
    )

    lines.append(
        "Secret values are hidden."
    )

    rows.append(
        [
            InlineKeyboardButton(
                "❌ Close",
                callback_data="bs:close",
            ),
        ]
    )

    return (
        "\n".join(lines),
        InlineKeyboardMarkup(rows),
    )


async def show_bs_menu(
    bot,
    chat_id,
    message_id=None,
    note="",
):
    """
    Display or update the private admin settings menu.
    """

    if not toolkits.is_admin(chat_id):
        raise PermissionError(
            "Admin settings require a private admin chat."
        )

    text, markup = await bs_menu()

    if note:
        text = note + "\n\n" + text

    if message_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=markup,
                parse_mode=PM,
            )

            return message_id

        except MessageNotModified:
            return message_id

        except RPCError as exc:
            log.info(
                "Admin menu edit failed: %s",
                type(exc).__name__,
            )

    message = await bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=markup,
        parse_mode=PM,
    )

    return message.id


async def _answer(
    query,
    text=None,
    show_alert=False,
):
    """
    Safely answer a Telegram callback query.
    """

    try:
        await query.answer(
            text=text,
            show_alert=show_alert,
        )

    except RPCError as exc:
        log.info(
            "Callback acknowledgement failed: %s",
            type(exc).__name__,
        )


async def _edit(query, text, markup=None):
    """
    Edit a callback message without exposing exception details.
    """

    try:
        await query.message.edit_text(
            text,
            reply_markup=markup,
            parse_mode=PM,
        )

        return True

    except MessageNotModified:
        return True

    except RPCError as exc:
        log.info(
            "Callback message edit failed: %s",
            type(exc).__name__,
        )

        return False


async def _delete_message(message):
    """
    Delete an inline menu or completed force-sub prompt.
    """

    if message is None:
        return

    try:
        await message.delete()

    except RPCError as exc:
        log.info(
            "Callback message deletion failed: %s",
            type(exc).__name__,
        )


def _job_done(task):
    """
    Release the reference to a force-sub retry job.

    Retrieve unexpected task exceptions without printing their text.
    """

    _BACKGROUND_JOBS.discard(task)

    if task.cancelled():
        return

    try:
        error = task.exception()

    except asyncio.CancelledError:
        return

    except Exception as exc:
        log.warning(
            "Background job inspection failed: %s",
            type(exc).__name__,
        )

        return

    if error is not None:
        log.warning(
            "Background job failed: %s",
            type(error).__name__,
        )


async def _on_force_sub(bot, query):
    """
    Retry a pending job after the user joins the required channel.
    """

    user = query.from_user
    message = query.message

    if (
        user is None
        or message is None
        or message.chat.type != enums.ChatType.PRIVATE
        or message.chat.id != user.id
    ):
        await _answer(
            query,
            "Please use the bot in private chat.",
            show_alert=True,
        )

        return

    if not await uploader.is_member(
        bot,
        user.id,
    ):
        await _answer(
            query,
            "You have not joined the required channel yet.",
            show_alert=True,
        )

        return

    if user.id in uploader.USER_JOB:
        await _answer(
            query,
            "You already have a task running.",
            show_alert=True,
        )

        return

    pending = uploader.take_pending(user.id)

    if not pending:
        await _answer(
            query,
            "Membership verified.",
        )

        await _edit(
            query,
            "Thank you for joining. Please send your link again.",
        )

        return

    await _answer(
        query,
        "Membership verified. Starting your download.",
    )

    await _delete_message(message)

    task = asyncio.create_task(
        uploader.run_job(
            bot,
            user,
            message.chat.id,
            pending,
        )
    )

    _BACKGROUND_JOBS.add(task)

    task.add_done_callback(_job_done)


async def _on_cancel(bot, query, job_id):
    """
    Cancel a job only if it belongs to the requesting user.
    """

    user = query.from_user
    message = query.message

    if (
        user is None
        or message is None
        or message.chat.type != enums.ChatType.PRIVATE
        or message.chat.id != user.id
    ):
        await _answer(
            query,
            "This task is not available in this chat.",
            show_alert=True,
        )

        return

    if not job_id:
        await _answer(
            query,
            "Invalid task.",
            show_alert=True,
        )

        return

    cancelled = uploader.cancel_job(
        job_id,
        user.id,
    )

    if cancelled:
        await _answer(
            query,
            "Cancelling your task. Please wait.",
        )

        return

    await _answer(
        query,
        "This task is already finished or does not belong to you.",
        show_alert=True,
    )


async def _on_help(bot, query, page):
    """
    Navigate the shared /start and /settings help pages.
    """

    if page == "close":
        await _answer(query)

        await _delete_message(
            query.message
        )

        return

    text, markup = help_page(page)

    await _answer(query)

    await _edit(
        query,
        text,
        markup,
    )


async def _on_bsetting(bot, query, parts):
    """
    Handle admin-only Set, Change, Remove, Cancel and Close buttons.
    """

    user = query.from_user
    message = query.message

    if user is None or not toolkits.is_admin(user.id):
        await _answer(
            query,
            "Admin only.",
            show_alert=True,
        )

        return

    if (
        message is None
        or message.chat.type != enums.ChatType.PRIVATE
        or message.chat.id != user.id
    ):
        await _answer(
            query,
            "Use /bsetting in your private chat with the bot.",
            show_alert=True,
        )

        return

    user_id = user.id
    chat_id = message.chat.id
    menu_id = message.id

    action = parts[1] if len(parts) > 1 else "menu"

    code = parts[2] if len(parts) > 2 else ""

    if ADMIN_LOCK.locked():
        await _answer(
            query,
            "A settings operation is in progress. Please wait.",
        )

        return

    async with ADMIN_LOCK:
        if action == "close":
            WAIT.pop(user_id, None)

            await _answer(query)

            await _delete_message(message)

            return

        if action == "menu":
            WAIT.pop(user_id, None)

            await _answer(query)

            await show_bs_menu(
                bot,
                chat_id,
                menu_id,
            )

            return

        if code not in KEYS:
            await _answer(
                query,
                "Unknown configuration option.",
                show_alert=True,
            )

            return

        key, label, _ = KEYS[code]

        if action == "set":
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "❌ Cancel",
                            callback_data="bs:menu",
                        ),
                    ],
                ]
            )

            prompt = (
                label
                + "\n\n"
                + PROMPTS[code]
                + "\n\n"
                + "Send your value within 5 minutes.\n"
                + "The bot will attempt to delete your input message."
            )

            await _answer(query)

            edited = await _edit(
                query,
                prompt,
                markup,
            )

            if not edited:
                WAIT.pop(user_id, None)

                await show_bs_menu(
                    bot,
                    chat_id,
                    note=(
                        "Could not open the input prompt. "
                        "Please try again."
                    ),
                )

                return

            WAIT[user_id] = {
                "code": code,
                "chat_id": chat_id,
                "menu_id": menu_id,
                "since": time.monotonic(),
            }

            return

        if action == "rm":
            WAIT.pop(user_id, None)

            await _answer(query)

            await dbmain.delete_bot_setting(key)

            if code == "ss":
                await core_client.stop_user()

            note = label + " removed."

            if code == "ss":
                note += (
                    "\nNormal upload mode (2000 MiB) is now active."
                )

            elif code == "log":
                note += (
                    "\nPremium upload mode requires a Log Channel."
                )

            elif code == "tb":
                note += (
                    "\nTerabox downloads require a valid ndus cookie."
                )

            elif code == "dw":
                note += (
                    "\nDiskwala browser downloads remain available."
                )

            await show_bs_menu(
                bot,
                chat_id,
                menu_id,
                note=note,
            )

            return

        await _answer(
            query,
            "Unknown configuration action.",
            show_alert=True,
        )


async def on_callback(bot, query):
    """
    Route registered inline callback prefixes.
    """

    if query.message is None:
        await _answer(
            query,
            "This message is no longer available.",
        )

        return

    data = query.data or ""

    if isinstance(data, bytes):
        try:
            data = data.decode("utf-8")

        except UnicodeDecodeError:
            await _answer(query)

            return

    parts = data.split(":")

    prefix = parts[0]

    try:
        if prefix == "fs":
            if len(parts) == 2 and parts[1] == "retry":
                await _on_force_sub(
                    bot,
                    query,
                )

            else:
                await _answer(query)

        elif prefix == "cx":
            if len(parts) == 2:
                await _on_cancel(
                    bot,
                    query,
                    parts[1],
                )

            else:
                await _answer(query)

        elif prefix == "st":
            if len(parts) == 2:
                await _on_help(
                    bot,
                    query,
                    parts[1],
                )

            else:
                await _answer(query)

        elif prefix == "bs":
            await _on_bsetting(
                bot,
                query,
                parts,
            )

        else:
            await _answer(query)

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Callback operation failed: %s",
            type(exc).__name__,
        )

        await _answer(
            query,
            "Could not complete this operation. Please try again.",
            show_alert=True,
        )


def register(app):
    """
    Register callbacks through the existing bot.py entry point.
    """

    app.add_handler(
        CallbackQueryHandler(
            on_callback,
            filters.regex(r"^(fs|cx|st|bs):"),
        ),
        group=0,
    )
