"""
handlers/uploader.py

Main pipeline: link handler, job control, download, splitting and sending.

Called by handlers/callback.py:
  is_member(bot, user_id)             force-sub check
  take_pending(user_id)               link saved while the user had not joined
  run_job(bot, user, chat_id, url)    the whole job for one link
  cancel_job(job_id, user_id)         the Cancel button

Called by bot.py:
  register(app)                       adds /start and the link handler
  cancel_all()                        stops running jobs on shutdown

Flow for one link:
  1. Resolve the link to a list of file items (resolver.py). Diskwala links
     use the resolver. Any other http(s) link is treated as a direct file link.
  2. For each item: download it (download.py), then send it to the user.
  3. Size rules (limits come from core/client.py get_limit):
       up to 2000 MiB                 the bot sends it
       up to 4000 MiB, Premium mode   the string session account uploads it
                                      to the Log Channel and the bot copies
                                      it to the user
       bigger                         split into file.ext.001, .002 ... of
                                      2000 MiB (4000 MiB in Premium mode),
                                      then the join help is sent
  4. Video, audio, image and other files are sent by type. /usettings
     decides video or document and the thumbnail quality.

One active job per user. At most MAX_ACTIVE_JOBS run at the same time.
Cancel works by cancelling the asyncio task of the job.
"""

import asyncio
import io
import logging
import os
import re
import uuid

from pyrogram import enums, filters
from pyrogram.errors import FloodWait, MessageNotModified, RPCError, UserNotParticipant
from pyrogram.handlers import MessageHandler
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import client as core_client
from core import dbmain
from handlers import download, resolver, toolkits

log = logging.getLogger("uploader")

PM = enums.ParseMode.DISABLED
MAX_ACTIVE_JOBS = 3
MAX_ERROR_LINES = 10
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

_slots = asyncio.Semaphore(MAX_ACTIVE_JOBS)
JOBS = {}        # job_id -> {"user_id", "task", "cancelled"}
USER_JOB = {}    # user_id -> job_id
PENDING = {}     # user_id -> link waiting for the force-sub join


class JobError(Exception):
    """The message is safe to show to the user."""


# ---------------------------------------------------------------------------
# File view for split uploads
# ---------------------------------------------------------------------------

class RangeFile(io.RawIOBase):
    """
    Read-only view of bytes start..end (inclusive) of a file.
    Pyrogram uploads it like a normal file, so a big file is split into
    parts without writing the parts to disk.
    """

    def __init__(self, path, start, end, name):
        super().__init__()
        self._fh = open(path, "rb")
        self._start = start
        self._size = end - start + 1
        self._pos = 0
        self.name = name
        self._fh.seek(start)

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self._pos

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_SET:
            pos = offset
        elif whence == io.SEEK_CUR:
            pos = self._pos + offset
        elif whence == io.SEEK_END:
            pos = self._size + offset
        else:
            raise ValueError("Invalid whence")
        self._pos = max(0, min(pos, self._size))
        self._fh.seek(self._start + self._pos)
        return self._pos

    def read(self, size=-1):
        remaining = self._size - self._pos
        if size is None or size < 0 or size > remaining:
            size = remaining
        if size <= 0:
            return b""
        data = self._fh.read(size)
        self._pos += len(data)
        return data

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def close(self):
        try:
            self._fh.close()
        finally:
            super().close()


# ---------------------------------------------------------------------------
# Status message
# ---------------------------------------------------------------------------

def _cancel_markup(job_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="cx:" + job_id)]])


async def _safe_edit(bot, chat_id, message_id, text, markup=None):
    if not message_id:
        return
    try:
        await bot.edit_message_text(chat_id, message_id, text, reply_markup=markup, parse_mode=PM)
    except MessageNotModified:
        pass
    except FloodWait:
        pass
    except RPCError as exc:
        log.debug("Status edit failed: %s", type(exc).__name__)


class _Reporter:
    """Progress text for the status message, at most one edit every 5 seconds."""

    def __init__(self, bot, chat_id, message_id, job_id):
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.job_id = job_id
        self.action = ""
        self.name = ""
        self.position = ""
        self.throttle = toolkits.Throttle()
        self.meter = toolkits.SpeedMeter()

    def phase(self, action, name, position=""):
        self.action = action
        self.name = name
        self.position = position
        self.throttle = toolkits.Throttle()
        self.meter = toolkits.SpeedMeter()

    # Must be a real "async def" method: Pyrogram runs other callbacks in a thread.
    async def update(self, done, total):
        if not self.throttle.ready():
            return
        speed, eta = self.meter.stats(done, total)
        text = toolkits.progress_text(self.action, self.name, done, total, speed, eta, self.position)
        await _safe_edit(self.bot, self.chat_id, self.message_id, text, _cancel_markup(self.job_id))


async def _with_flood(factory, tries=3):
    """Run an API call and wait out FloodWait."""
    for attempt in range(tries):
        try:
            return await factory()
        except FloodWait as exc:
            if attempt == tries - 1:
                raise
            await asyncio.sleep(int(exc.value) + 1)


# ---------------------------------------------------------------------------
# Force subscribe
# ---------------------------------------------------------------------------

async def is_member(bot, user_id):
    """True when no Force Sub Channel is set, the user is the admin, or the user joined."""
    if toolkits.is_admin(user_id):
        return True
    channel = await dbmain.get_bot_setting("force_sub_channel")
    if not channel:
        return True
    try:
        member = await bot.get_chat_member(channel, user_id)
    except UserNotParticipant:
        return False
    except RPCError as exc:
        log.warning("Force-sub check failed: %s", type(exc).__name__)
        return True
    if member.status in (enums.ChatMemberStatus.LEFT, enums.ChatMemberStatus.BANNED):
        return False
    if member.status == enums.ChatMemberStatus.RESTRICTED:
        return bool(getattr(member, "is_member", True))
    return True


def take_pending(user_id):
    return PENDING.pop(int(user_id), None)


async def _channel_link(bot, channel):
    try:
        chat = await bot.get_chat(channel)
        if chat.username:
            return "https://t.me/" + chat.username
        if chat.invite_link:
            return chat.invite_link
        return await bot.export_chat_invite_link(chat.id)
    except RPCError as exc:
        log.info("No invite link for the force-sub channel: %s", type(exc).__name__)
        return None


async def _force_sub_prompt(bot, chat_id, user_id, url):
    PENDING[int(user_id)] = url
    channel = await dbmain.get_bot_setting("force_sub_channel")
    link = await _channel_link(bot, channel) if channel else None
    rows = []
    if link:
        rows.append([InlineKeyboardButton("Join channel", url=link)])
    rows.append([InlineKeyboardButton("I joined, try again", callback_data="fs:retry")])
    await bot.send_message(
        chat_id,
        "Please join our channel to use this bot. After joining, tap the button below.",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode=PM,
    )


# ---------------------------------------------------------------------------
# Job control
# ---------------------------------------------------------------------------

def cancel_job(job_id, user_id):
    job = JOBS.get(job_id)
    if job is None:
        return False
    if job["user_id"] != int(user_id) and not toolkits.is_admin(user_id):
        return False
    job["cancelled"] = True
    job["task"].cancel()
    return True


async def cancel_all():
    tasks = [job["task"] for job in JOBS.values()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _cleanup_job_files(job_id):
    """Remove every temp file of this job (downloads, frames, thumbnails)."""
    prefix = job_id + "_"
    try:
        for entry in os.listdir(toolkits.TEMP_DIR):
            if entry.startswith(prefix):
                toolkits.remove_file(os.path.join(toolkits.TEMP_DIR, entry))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Resolve
# ---------------------------------------------------------------------------

async def _resolve(url):
    if resolver.source_of(url):
        items = await resolver.resolve(url)
    else:
        items = [await download.probe_item(url)]
    if not items:
        raise JobError("No files were found at this link.")
    return items


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

async def _deliver(bot, chat_id, method, kwargs, progress, via_user):
    """
    Send with the bot, or with the Premium user client.
    Premium: the user client posts in the Log Channel and the bot copies
    the message to the user.
    """
    if via_user:
        sender = core_client.get_user_client()
        target = await dbmain.get_bot_setting("log_channel")
        if sender is None or not target:
            raise JobError("Premium mode is not ready. Please ask the admin to check /bsetting.")
    else:
        sender, target = bot, chat_id

    message = await _with_flood(
        lambda: getattr(sender, method)(target, progress=progress, **kwargs)
    )
    if via_user:
        await _with_flood(lambda: bot.copy_message(chat_id, target, message.id))
    return message


async def _send_preview(bot, chat_id, preview, name):
    """HD or 4K preview image. Best effort only."""
    try:
        caption = "Preview: " + name
        if await asyncio.to_thread(toolkits.photo_ok, preview):
            await _with_flood(lambda: bot.send_photo(chat_id, preview, caption=caption, parse_mode=PM))
        else:
            await _with_flood(lambda: bot.send_document(
                chat_id, preview, caption=caption, parse_mode=PM, force_document=True))
    except Exception as exc:
        log.warning("Preview not sent: %s", type(exc).__name__)


async def _send_whole(bot, chat_id, path, name, media, settings, reporter, position, via_user):
    thumbs = {"thumb": None, "preview": None}
    try:
        if media == "video":
            meta = await asyncio.to_thread(toolkits.video_meta, path)
            thumbs = await toolkits.make_thumbs(path, meta["duration"], settings["thumb_quality"])
            if settings["video_as_document"]:
                method = "send_document"
                kwargs = {"document": path, "thumb": thumbs["thumb"], "force_document": True}
            else:
                method = "send_video"
                kwargs = {"video": path, "duration": meta["duration"], "width": meta["width"],
                          "height": meta["height"], "thumb": thumbs["thumb"], "supports_streaming": True}
        elif media == "audio":
            meta = await asyncio.to_thread(toolkits.audio_meta, path)
            method = "send_audio"
            kwargs = {"audio": path, "duration": meta["duration"],
                      "performer": meta["performer"], "title": meta["title"]}
        elif media == "image" and await asyncio.to_thread(toolkits.photo_ok, path):
            method = "send_photo"
            kwargs = {"photo": path}
        else:
            method = "send_document"
            kwargs = {"document": path, "force_document": True}

        if method != "send_photo":
            kwargs["file_name"] = name
        kwargs["caption"] = name
        kwargs["parse_mode"] = PM

        reporter.phase("Uploading", name, position)
        await _deliver(bot, chat_id, method, kwargs, reporter.update, via_user)

        if thumbs.get("preview"):
            await _send_preview(bot, chat_id, thumbs["preview"], name)
    finally:
        toolkits.drop_thumbs(thumbs)


async def _send_parts(bot, chat_id, path, name, size, part_limit, reporter, position, via_user):
    ranges = toolkits.part_ranges(size, part_limit)
    count = len(ranges)
    for index, start, end in ranges:
        part_name = toolkits.part_name(name, index)
        handle = RangeFile(path, start, end, part_name)
        try:
            reporter.phase("Uploading part %d of %d" % (index, count), part_name, position)
            kwargs = {
                "document": handle,
                "file_name": part_name,
                "force_document": True,
                "caption": "%s (part %d of %d)" % (name, index, count),
                "parse_mode": PM,
            }
            await _deliver(bot, chat_id, "send_document", kwargs, reporter.update, via_user)
        finally:
            handle.close()
    await bot.send_message(chat_id, toolkits.join_help(name, count), parse_mode=PM)


async def _send_file(bot, chat_id, path, name, size, item, settings, reporter, position):
    media = item.get("media") or toolkits.media_type(name, item.get("content_type", ""))
    limit, premium = await core_client.get_limit()

    if size <= core_client.LIMIT_NORMAL:
        await _send_whole(bot, chat_id, path, name, media, settings, reporter, position, False)
    elif premium and size <= limit:
        await _send_whole(bot, chat_id, path, name, media, settings, reporter, position, True)
    else:
        await _send_parts(bot, chat_id, path, name, size, limit, reporter, position, premium)


async def _log_event(bot, user, name, size, via_user):
    """Short note in the Log Channel. In Premium mode the file itself is already there."""
    if via_user:
        return
    try:
        channel = await dbmain.get_bot_setting("log_channel")
        if channel:
            text = "User: %s (%s)\nFile: %s\nSize: %s" % (
                user.first_name or "-", user.id, name, toolkits.human_size(size))
            await bot.send_message(channel, text, parse_mode=PM)
    except Exception as exc:
        log.debug("Log note not sent: %s", type(exc).__name__)


# ---------------------------------------------------------------------------
# One item: download, then send
# ---------------------------------------------------------------------------

async def _handle_item(bot, user, chat_id, job_id, item, settings, reporter, position):
    name = toolkits.clean_filename(item.get("name"), "file")
    path = toolkits.new_temp_path(job_id, name)
    connections = download.SPEED_CONNECTIONS.get(settings.get("speed_mode"), 8)
    try:
        reporter.phase("Downloading", name, position)
        try:
            size = await download.fetch(item, path, connections, reporter.update)
        except download.LinkExpired:
            fresh = await resolver.refresh_url(item)
            if not fresh:
                raise download.DownloadError("The download link expired. Please send the link again.")
            item = fresh
            reporter.phase("Downloading", name, position)
            size = await download.fetch(item, path, connections, reporter.update)

        await _send_file(bot, chat_id, path, name, size, item, settings, reporter, position)
        limit, premium = await core_client.get_limit()
        await _log_event(bot, user, name, size, premium and size > core_client.LIMIT_NORMAL)
    finally:
        toolkits.remove_file(path)


async def _process(bot, user, chat_id, url, job_id, status_id):
    reporter = _Reporter(bot, chat_id, status_id, job_id)
    settings = await dbmain.get_user_settings(user.id)
    items = await _resolve(url)

    total = len(items)
    sent = 0
    errors = []
    for index, item in enumerate(items, 1):
        position = "%d/%d" % (index, total) if total > 1 else ""
        name = toolkits.clean_filename(item.get("name"), "file")
        try:
            await _handle_item(bot, user, chat_id, job_id, item, settings, reporter, position)
            sent += 1
        except (JobError, download.DownloadError, resolver.ResolveError) as exc:
            errors.append((name, str(exc)))
        except FloodWait as exc:
            errors.append((name, "Telegram asked to wait %s seconds. Try again later." % exc.value))
        except RPCError as exc:
            log.warning("Sending failed: %s", type(exc).__name__)
            errors.append((name, "Telegram refused the file (" + type(exc).__name__ + ")."))
        except Exception as exc:
            log.exception("Unexpected error in a job")
            errors.append((name, "Something went wrong (" + type(exc).__name__ + ")."))

    if total == 1:
        if sent:
            try:
                await bot.delete_messages(chat_id, status_id)
            except RPCError:
                pass
        else:
            await _safe_edit(bot, chat_id, status_id, errors[0][1])
        return

    lines = ["Done. Sent %d of %d files." % (sent, total)]
    if errors:
        lines.append("")
        lines.append("Not sent:")
        for name, reason in errors[:MAX_ERROR_LINES]:
            lines.append("- " + name + ": " + reason)
        if len(errors) > MAX_ERROR_LINES:
            lines.append("and %d more." % (len(errors) - MAX_ERROR_LINES))
    await _safe_edit(bot, chat_id, status_id, "\n".join(lines))


async def run_job(bot, user, chat_id, url):
    user_id = user.id
    if user_id in USER_JOB:
        try:
            await bot.send_message(
                chat_id,
                "You already have a task running. Wait for it to finish or tap Cancel on it.",
                parse_mode=PM,
            )
        except RPCError:
            pass
        return

    job_id = uuid.uuid4().hex[:8]
    JOBS[job_id] = {"user_id": user_id, "task": asyncio.current_task(), "cancelled": False}
    USER_JOB[user_id] = job_id
    status_id = None
    try:
        status = await bot.send_message(
            chat_id, "Checking your link...", reply_markup=_cancel_markup(job_id), parse_mode=PM
        )
        status_id = status.id
        if _slots.locked():
            await _safe_edit(bot, chat_id, status_id,
                             "Many tasks are running. Yours starts soon.", _cancel_markup(job_id))
        async with _slots:
            await _process(bot, user, chat_id, url, job_id, status_id)
    except asyncio.CancelledError:
        if JOBS.get(job_id, {}).get("cancelled"):
            await _safe_edit(bot, chat_id, status_id, "Cancelled.")
        else:
            raise
    except (JobError, download.DownloadError, resolver.ResolveError) as exc:
        await _safe_edit(bot, chat_id, status_id, str(exc))
    except RPCError as exc:
        log.warning("Job failed: %s", type(exc).__name__)
    except Exception as exc:
        log.exception("Unexpected job error")
        await _safe_edit(bot, chat_id, status_id, "Something went wrong (" + type(exc).__name__ + ").")
    finally:
        JOBS.pop(job_id, None)
        if USER_JOB.get(user_id) == job_id:
            USER_JOB.pop(user_id, None)
        _cleanup_job_files(job_id)


# ---------------------------------------------------------------------------
# Message handlers
# ---------------------------------------------------------------------------

def _clean_url(url):
    return url.rstrip(".,;:!?)]}>'\"")


async def _remember_user(user):
    try:
        await dbmain.add_user(user.id, user.first_name or "")
    except Exception as exc:
        log.warning("Could not save user: %s", type(exc).__name__)


async def _on_start(bot, message):
    user = message.from_user
    if user is None:
        return
    await _remember_user(user)
    from handlers import callback          # imported here: callback imports this module
    text, markup = callback.help_page("main")
    try:
        await message.reply_text(text, reply_markup=markup, parse_mode=PM)
    except RPCError as exc:
        log.warning("Start reply failed: %s", type(exc).__name__)


async def _on_text(bot, message):
    user = message.from_user
    if user is None:
        return
    found = [_clean_url(u) for u in URL_RE.findall(message.text or "")]
    urls = list(dict.fromkeys(u for u in found if u))
    if not urls:
        await message.reply_text("Please send a link to a file. Use /settings for help.", parse_mode=PM)
        return
    if len(urls) > 1:
        await message.reply_text("Please send one link at a time.", parse_mode=PM)
        return

    await _remember_user(user)
    if not await is_member(bot, user.id):
        await _force_sub_prompt(bot, message.chat.id, user.id, urls[0])
        return
    if user.id in USER_JOB:
        await message.reply_text(
            "You already have a task running. Wait for it to finish or tap Cancel on it.", parse_mode=PM)
        return
    asyncio.create_task(run_job(bot, user, message.chat.id, urls[0]))


def register(app):
    app.add_handler(
        MessageHandler(_on_start, filters.command("start") & filters.private & filters.incoming),
        group=1,
    )
    app.add_handler(
        MessageHandler(
            _on_text,
            filters.private & filters.incoming & filters.text & ~filters.regex(r"^/"),
        ),
        group=1,
    )
