"""
plugins/settings.py

/settings for all users: general help.
Shows how to use the bot, which links and file types are supported,
and the size limits. Any future general settings go here.

The help page texts and buttons are in handlers/callback.py (help_page),
and the st:... buttons are handled there too.
"""

import logging

from pyrogram import Client, enums, filters
from pyrogram.errors import RPCError

from core import dbmain
from handlers import callback

log = logging.getLogger("settings")

PM = enums.ParseMode.DISABLED


@Client.on_message(filters.command("settings") & filters.incoming, group=0)
async def settings_cmd(bot, message):
    user = message.from_user
    if user is not None and message.chat.type == enums.ChatType.PRIVATE:
        try:
            await dbmain.add_user(user.id, user.first_name or "")
        except Exception as exc:
            log.warning("Could not save user: %s", type(exc).__name__)

    text, markup = callback.help_page("main")
    try:
        await message.reply_text(text, reply_markup=markup, parse_mode=PM)
    except RPCError as exc:
        log.warning("Settings reply failed: %s", type(exc).__name__)
