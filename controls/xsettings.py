"""
controls/xsettings.py

General /settings command for all users.

Help topics:
    - Terabox and Diskwala downloads.
    - Single-file and folder links.
    - Multiple links.
    - Supported file types.
    - Normal and Premium upload limits.
    - Automatic file splitting.
    - Personal preferences through /usettings.

Help content and inline navigation are managed by
handlers/callback.py.
"""

import asyncio
import logging

from pyrogram import Client, enums, filters
from pyrogram.errors import RPCError

from core import dbmain

from handlers import callback


log = logging.getLogger("settings")

PM = enums.ParseMode.DISABLED


@Client.on_message(
    filters.command("settings")
    & filters.incoming,
    group=0,
)
async def settings_cmd(bot, message):
    """
    Display the general help and supported-services menu.
    """

    user = message.from_user

    if (
        user is not None
        and message.chat.type == enums.ChatType.PRIVATE
    ):
        try:
            await dbmain.add_user(
                user.id,
                user.first_name or "",
            )

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            log.warning(
                "Settings user registration failed: %s",
                type(exc).__name__,
            )

    text, markup = callback.help_page(
        "main"
    )

    try:
        await message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=PM,
        )

    except asyncio.CancelledError:
        raise

    except RPCError as exc:
        log.warning(
            "General settings reply failed: %s",
            type(exc).__name__,
        )
