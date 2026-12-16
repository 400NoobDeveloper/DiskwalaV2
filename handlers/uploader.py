"""
handlers/uploader.py

Telegram link-to-delivery pipeline.

Responsibilities:
    - Private-chat link handling.
    - Multiple links in a single message.
    - Force-subscription checks.
    - One active job per user.
    - Background progress reporting.
    - Download and upload cancellation.
    - Sequential folder processing.
    - Normal and Premium Telegram delivery.
    - Split-file delivery without duplicating files on disk.
    - Temporary-file cleanup.
    - Safe user-facing errors.

Public interfaces:
    register(app)
    run_job(bot, user, chat_id, url)
    cancel_job(job_id, user_id)
    cancel_all()
    take_pending(user_id)
    is_member(bot, user_id)
    USER_JOB
"""

import asyncio
import io
import logging
import os
import re
import time
import uuid

from pyrogram import enums, filters
from pyrogram.errors import (
    FloodWait,
    MessageNotModified,
    RPCError,
    UserNotParticipant,
)
from pyrogram.handlers import MessageHandler
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from core import client as core_client
from core import dbmain

from handlers import download, resolver, toolkits


log = logging.getLogger("uploader")

PM = enums.ParseMode.DISABLED

MAX_ACTIVE_JOBS = 3
MAX_ERROR_LINES = 10

PROGRESS_INTERVAL = 5.0
STATUS_EDIT_TIMEOUT = 20
MAX_STATUS_LENGTH = 3900

URL_RE = re.compile(
    r"https?://[^\s<>\"']+",
    re.IGNORECASE,
)

_slots = asyncio.Semaphore(MAX_ACTIVE_JOBS)

JOBS = {}
USER_JOB = {}
PENDING = {}

_BACKGROUND_TASKS = set()


class JobError(Exception):
    """An error containing a safe user-facing message."""


class RangeFile(io.RawIOBase):
    """
    A seekable read-only view over a range of an existing file.

    Pyrofork treats this as a normal binary file. The original file
    remains on disk and individual split parts are not duplicated.

    Both start and end are inclusive.
    """

    def __init__(self, path, start, end, name):
        super().__init__()

        self._fh = None
        self._start = int(start)
        self._size = int(end) - self._start + 1
        self._pos = 0

        self.name = str(name)

        if self._start < 0 or self._size <= 0:
            raise ValueError("Invalid file range.")

        self._fh = open(
            path,
            "rb",
            buffering=1024 * 1024,
        )

        try:
            actual = os.fstat(self._fh.fileno()).st_size

            if self._start + self._size > actual:
                raise ValueError(
                    "The requested range exceeds the file size."
                )

            self._fh.seek(self._start)

        except BaseException:
            self._fh.close()
            raise

    def readable(self):
        return True

    def writable(self):
        return False

    def seekable(self):
        return True

    def tell(self):
        if self.closed:
            raise ValueError("I/O operation on closed file.")

        return self._pos

    def seek(self, offset, whence=io.SEEK_SET):
        if self.closed:
            raise ValueError("I/O operation on closed file.")

        offset = int(offset)

        if whence == io.SEEK_SET:
            position = offset

        elif whence == io.SEEK_CUR:
            position = self._pos + offset

        elif whence == io.SEEK_END:
            position = self._size + offset

        else:
            raise ValueError("Invalid seek mode.")

        if position < 0:
            raise ValueError("Negative seek position.")

        self._pos = position

        self._fh.seek(
            self._start + min(position, self._size)
        )

        return self._pos

    def read(self, size=-1):
        if self.closed:
            raise ValueError("I/O operation on closed file.")

        remaining = self._size - self._pos

        if remaining <= 0:
            return b""

        if size is None or size < 0:
            size = remaining

        size = min(int(size), remaining)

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
            if self._fh is not None:
                self._fh.close()
        finally:
            super().close()


def _safe_int(value):
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError, OverflowError):
        return 0


def _clean_url(url):
    return str(url or "").strip().rstrip(
        ".,;:!?)]}>'\""
    )


def _extract_urls(text):
    """
    Extract HTTP and HTTPS links, preserving their original order.

    Duplicate links in the same message are processed only once.
    """

    result = []
    seen = set()

    for match in URL_RE.finditer(str(text or "")):
        url = _clean_url(match.group(0))

        if not url or url in seen:
            continue

        seen.add(url)
        result.append(url)

    return result


def _normalise_urls(value):
    """
    Accept a single URL, a message containing URLs, or an iterable
    of URLs saved by the force-subscription retry handler.
    """

    if isinstance(value, str):
        return _extract_urls(value)

    if not isinstance(value, (tuple, list)):
        return []

    result = []
    seen = set()

    for entry in value:
        if not isinstance(entry, str):
            continue

        for url in _extract_urls(entry):
            if url in seen:
                continue

            seen.add(url)
            result.append(url)

    return result


def _safe_filename(value):
    """
    Clean a filename while keeping the temporary path within
    common filesystem component-length limits.
    """

    name = toolkits.clean_filename(
        value,
        "file",
    )

    if len(name.encode("utf-8")) <= 180:
        return name

    root, extension = os.path.splitext(name)

    extension = (
        extension.encode("utf-8")[:32]
        .decode("utf-8", errors="ignore")
    )

    available = max(
        1,
        180 - len(extension.encode("utf-8")),
    )

    root = (
        root.encode("utf-8")[:available]
        .decode("utf-8", errors="ignore")
        .strip(" .")
    )

    return (root or "file") + extension


def _display_name(value):
    name = _safe_filename(value)

    if len(name) <= 120:
        return name

    root, extension = os.path.splitext(name)

    return root[:100] + "…" + extension[:19]


def _human_time(seconds):
    if seconds is None:
        return "—"

    try:
        seconds = int(seconds)
    except (TypeError, ValueError, OverflowError):
        return "—"

    if seconds < 0:
        return "—"

    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _human_size(value):
    return toolkits.human_size(
        max(0, value or 0)
    )


def _progress_bar(percent, width=14):
    percent = max(
        0.0,
        min(float(percent), 100.0),
    )

    completed = int(
        width * percent / 100.0
    )

    return (
        "▰" * completed
        + "▱" * (width - completed)
    )


def _cancel_markup(job_id):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✖ Cancel",
                    callback_data="cx:" + job_id,
                )
            ]
        ]
    )


def _exception_name(exc):
    return type(exc).__name__


def _safe_error(exc, stage):
    """
    Translate internal errors into fixed, non-sensitive messages.

    Raw resolver, network and Telegram exception text is never
    forwarded directly to the user.
    """

    if isinstance(exc, JobError):
        return str(exc)

    if isinstance(exc, FloodWait):
        return (
            "Telegram is temporarily limiting requests. "
            "Please try again later."
        )

    if isinstance(exc, asyncio.TimeoutError):
        if stage == "Resolving link":
            return (
                "The link took too long to resolve. "
                "Please try again later."
            )

        if stage == "Uploading":
            return (
                "The upload timed out. "
                "Please try again later."
            )

        return (
            "The download timed out. "
            "Please try again later."
        )

    if isinstance(exc, RPCError):
        error_name = _exception_name(exc).lower()

        if any(
            token in error_name
            for token in (
                "filepartstoobig",
                "filetoobig",
                "filepartsinvalid",
            )
        ):
            return (
                "The file is too large for the available "
                "Telegram upload limit."
            )

        if any(
            token in error_name
            for token in (
                "chatwriteforbidden",
                "channelprivate",
                "chatadminrequired",
            )
        ):
            return (
                "Telegram delivery is unavailable. "
                "The administrator must check the channel permissions."
            )

        return (
            "Telegram could not deliver this file. "
            "Please try again later."
        )

    if isinstance(
        exc,
        (
            resolver.ResolveError,
            download.DownloadError,
        ),
    ):
        text = str(exc).lower()

        if (
            "cookie" in text
            or "ndus" in text
        ):
            if any(
                word in text
                for word in (
                    "expired",
                    "invalid",
                    "rejected",
                    "update",
                )
            ):
                return (
                    "The Terabox session has expired or is invalid. "
                    "The administrator must update the ndus cookie "
                    "in /bsetting."
                )

            return (
                "This Terabox link requires a signed-in session. "
                "The administrator must set the ndus cookie "
                "in /bsetting."
            )

        if any(
            word in text
            for word in (
                "chromium",
                "browser executable",
                "playwright is not installed",
                "executable doesn't exist",
            )
        ):
            return (
                "The DiskWala browser is unavailable. "
                "The administrator must check the Chromium installation."
            )

        if any(
            word in text
            for word in (
                "disk space",
                "free space",
                "no_disk_space",
                "not enough space",
                "disk full",
            )
        ):
            return (
                "The server does not have enough free disk space "
                "for this file."
            )

        if any(
            word in text
            for word in (
                "too large",
                "too big",
                "file size limit",
            )
        ):
            return (
                "This file is too large for the available "
                "server or Telegram limits."
            )

        if any(
            word in text
            for word in (
                "rate limit",
                "rate-limit",
                "429",
                "too many requests",
            )
        ):
            return (
                "The file server is temporarily limiting downloads. "
                "Please try again later."
            )

        if any(
            word in text
            for word in (
                "private",
                "unavailable",
                "not found",
                "deleted",
                "expired",
                "invalid share",
                "invalid link",
                "no downloadable",
                "no files",
                "404",
                "410",
            )
        ):
            return (
                "The link is unavailable, expired, private "
                "or no longer contains downloadable files."
            )

        if stage == "Resolving link":
            return (
                "The link could not be resolved. "
                "It may be unavailable or temporarily inaccessible."
            )

        return (
            "The download failed. "
            "The file server may be temporarily unavailable."
        )

    if isinstance(exc, OSError):
        if getattr(exc, "errno", None) == 28:
            return (
                "The server does not have enough free disk space."
            )

    if stage == "Resolving link":
        return (
            "The link could not be resolved. "
            "Please try again later."
        )

    if stage == "Uploading":
        return (
            "The upload failed. "
            "Please try again later."
        )

    if stage == "Downloading":
        return (
            "The download failed. "
            "Please try again later."
        )

    return (
        "The task could not be completed. "
        "Please try again later."
    )


async def _with_flood(factory, tries=3):
    """
    Retry Telegram delivery calls after a FloodWait.

    Progress-message edits use their own background retry mechanism.
    """

    for attempt in range(tries):
        try:
            return await factory()

        except FloodWait as exc:
            if attempt + 1 >= tries:
                raise

            delay = max(
                1,
                _safe_int(exc.value),
            )

            await asyncio.sleep(delay + 1)


class _Reporter:
    """
    A single status message for one entire user job.

    Transfer callbacks only update in-memory counters.

    A separate asyncio task handles status rendering, message edits,
    Telegram FloodWait responses and periodic elapsed-time updates.
    """

    def __init__(
        self,
        bot,
        chat_id,
        job_id,
        link_count,
    ):
        self.bot = bot
        self.chat_id = chat_id
        self.job_id = job_id

        self.message_id = None

        self.started = time.monotonic()
        self.phase_started = self.started

        self.action = "Resolving link"
        self.name = ""

        self.link_index = 1
        self.link_count = max(
            1,
            int(link_count),
        )

        self.resolved_links = 0

        self.file_index = 0
        self.file_count = 0

        self.part_index = 0
        self.part_count = 0

        self.done = 0
        self.total = 0

        self.discovered_size = 0
        self.discovered_files = 0

        self._sample_time = self.started
        self._sample_done = 0
        self._speed = 0.0

        self._last_edit = 0.0
        self._last_text = ""

        self._flood_until = 0.0

        self._wake = asyncio.Event()
        self._task = None

        self._closed = False
        self._disabled = False

        self._queued = False

    async def start(self):
        text = self.render()

        status = await _with_flood(
            lambda: self.bot.send_message(
                self.chat_id,
                text,
                reply_markup=_cancel_markup(
                    self.job_id
                ),
                parse_mode=PM,
                disable_web_page_preview=True,
            )
        )

        if status is None:
            raise JobError(
                "Telegram could not create the task status."
            )

        self.message_id = status.id

        self._last_text = text
        self._last_edit = time.monotonic()

        self._task = asyncio.create_task(
            self._worker()
        )

    def set_queued(self, queued):
        self._queued = bool(queued)
        self._wake.set()

    def resolving(
        self,
        index,
        count,
        completed,
        discovered_files,
        discovered_size,
    ):
        self.action = "Resolving link"

        self.link_index = max(1, int(index))
        self.link_count = max(1, int(count))

        self.resolved_links = max(
            0,
            int(completed),
        )

        self.discovered_files = max(
            0,
            int(discovered_files),
        )

        self.discovered_size = _safe_int(
            discovered_size
        )

        self.name = ""

        self.file_index = 0
        self.file_count = 0

        self.part_index = 0
        self.part_count = 0

        self.done = 0
        self.total = 0

        self._wake.set()

    def phase(
        self,
        action,
        name,
        file_index,
        file_count,
        total=0,
        part_index=0,
        part_count=0,
    ):
        now = time.monotonic()

        self.action = str(action)
        self.name = _display_name(name)

        self.file_index = max(
            0,
            int(file_index),
        )

        self.file_count = max(
            0,
            int(file_count),
        )

        self.part_index = max(
            0,
            int(part_index),
        )

        self.part_count = max(
            0,
            int(part_count),
        )

        self.phase_started = now

        self.done = 0
        self.total = _safe_int(total)

        self._sample_done = 0
        self._sample_time = now
        self._speed = 0.0

        self._queued = False

        self._wake.set()

    async def update(self, done, total):
        """
        Real async callback for the download engine and Pyrofork.

        There are intentionally no network calls, Telegram edits,
        sleeps or disk operations in this callback.
        """

        if self._closed:
            return

        current = _safe_int(done)
        expected = _safe_int(total)

        if expected:
            self.total = expected

        if current < self.done:
            self._sample_time = time.monotonic()
            self._sample_done = current
            self._speed = 0.0

        self.done = current

        if self.total and self.done > self.total:
            self.done = self.total

    def _current_speed(self, now):
        elapsed = now - self._sample_time

        if elapsed >= 1.0:
            difference = max(
                0,
                self.done - self._sample_done,
            )

            self._speed = difference / elapsed

            self._sample_done = self.done
            self._sample_time = now

        elif self._speed <= 0 and self.done:
            phase_elapsed = max(
                0.001,
                now - self.phase_started,
            )

            self._speed = self.done / phase_elapsed

        return self._speed

    def render(self):
        now = time.monotonic()

        elapsed = _human_time(
            now - self.started
        )

        if self.action == "Resolving link":
            percent = min(
                100.0,
                (
                    self.resolved_links
                    / max(1, self.link_count)
                )
                * 100.0,
            )

            lines = [
                "🔎 Resolving link",
                "",
            ]

            if self.link_count > 1:
                lines.append(
                    f"Link {self.link_index}/{self.link_count}"
                )

            if self._queued:
                lines.append(
                    "Waiting for a download slot."
                )

            if self.discovered_files:
                lines.append(
                    f"Files found: {self.discovered_files}"
                )

            lines.extend(
                [
                    _progress_bar(percent)
                    + f" {percent:.1f}%",
                    "",
                    "📦 Size: "
                    + _human_size(self.discovered_size)
                    + " / Unknown",
                    "⚡ Speed: —",
                    "⏳ ETA: —",
                    "🕒 Elapsed: " + elapsed,
                ]
            )

            return "\n".join(lines)

        if self.action == "Uploading":
            heading = "📤 Uploading"
        else:
            heading = "📥 Downloading"

        speed = self._current_speed(now)

        if self.total > 0:
            percent = min(
                100.0,
                self.done * 100.0 / self.total,
            )

            total_text = _human_size(
                self.total
            )

            if self.done >= self.total:
                eta = 0

            elif speed > 0:
                eta = (
                    self.total - self.done
                ) / speed

            else:
                eta = None

            percentage = f"{percent:.1f}%"

        else:
            percent = 0.0
            total_text = "Unknown"
            eta = None
            percentage = "—%"

        lines = [
            heading,
            "",
        ]

        if self.file_count > 1:
            lines.append(
                f"File {self.file_index}/{self.file_count}"
            )

        if self.part_count > 1:
            lines.append(
                f"Part {self.part_index}/{self.part_count}"
            )

        if self.name:
            lines.append(
                "📄 " + self.name
            )

        lines.extend(
            [
                "",
                _progress_bar(percent)
                + " "
                + percentage,
                "",
                "📦 Size: "
                + _human_size(self.done)
                + " / "
                + total_text,
                "⚡ Speed: "
                + _human_size(speed)
                + "/s",
                "⏳ ETA: "
                + _human_time(eta),
                "🕒 Elapsed: "
                + elapsed,
            ]
        )

        return "\n".join(lines)

    async def _edit(self, text, markup):
        if self._disabled or not self.message_id:
            return "disabled"

        text = str(text)[:MAX_STATUS_LENGTH]

        try:
            await asyncio.wait_for(
                self.bot.edit_message_text(
                    chat_id=self.chat_id,
                    message_id=self.message_id,
                    text=text,
                    reply_markup=markup,
                    parse_mode=PM,
                    disable_web_page_preview=True,
                ),
                timeout=STATUS_EDIT_TIMEOUT,
            )

            self._last_text = text

            return "ok"

        except MessageNotModified:
            self._last_text = text
            return "ok"

        except FloodWait as exc:
            delay = max(
                1,
                _safe_int(exc.value),
            )

            self._flood_until = max(
                self._flood_until,
                time.monotonic() + delay + 1,
            )

            return "flood"

        except asyncio.CancelledError:
            raise

        except RPCError as exc:
            error_name = _exception_name(exc)

            if error_name in {
                "MessageIdInvalid",
                "MessageEditTimeExpired",
                "MessageAuthorRequired",
                "MessageEmpty",
                "ChatWriteForbidden",
                "UserIsBlocked",
                "PeerIdInvalid",
                "MessageNotFound",
            }:
                self._disabled = True

                return "disabled"

            log.debug(
                "Status edit rejected: %s",
                error_name,
            )

            return "retry"

        except Exception as exc:
            log.debug(
                "Status edit unavailable: %s",
                _exception_name(exc),
            )

            return "retry"

        finally:
            self._last_edit = time.monotonic()

    async def _worker(self):
        """
        Sole owner of normal status-message edits.

        A slow Telegram edit never delays a download or upload.
        """

        try:
            while not self._closed:
                if self._disabled:
                    return

                now = time.monotonic()

                next_edit = max(
                    self._last_edit + PROGRESS_INTERVAL,
                    self._flood_until,
                )

                delay = max(
                    0.0,
                    next_edit - now,
                )

                if delay > 0:
                    self._wake.clear()

                    try:
                        await asyncio.wait_for(
                            self._wake.wait(),
                            timeout=delay,
                        )

                    except asyncio.TimeoutError:
                        pass

                    continue

                if self._closed:
                    return

                text = self.render()

                if text == self._last_text:
                    self._last_edit = time.monotonic()
                    continue

                result = await self._edit(
                    text,
                    _cancel_markup(
                        self.job_id
                    ),
                )

                if result == "disabled":
                    return

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            log.warning(
                "Status worker stopped: %s",
                _exception_name(exc),
            )

    async def stop(self):
        self._closed = True
        self._wake.set()

        task = self._task
        self._task = None

        if task is not None:
            if not task.done():
                task.cancel()

            await asyncio.gather(
                task,
                return_exceptions=True,
            )

    async def finish(self, text, markup=None):
        """
        Stop intermediate edits before publishing the final status.

        The final edit is serialized after the progress worker,
        preventing an old progress update from replacing the result.
        """

        await self.stop()

        if self._disabled or not self.message_id:
            return

        for attempt in range(3):
            now = time.monotonic()

            delay = max(
                0.0,
                self._flood_until - now,
                self._last_edit + PROGRESS_INTERVAL - now,
            )

            if delay > 0:
                await asyncio.sleep(delay)

            result = await self._edit(
                text,
                markup,
            )

            if result in ("ok", "disabled"):
                return

            if attempt == 2:
                return


async def is_member(bot, user_id):
    """
    Return whether the user may use the bot.

    A missing force-sub channel disables the requirement.
    Administrators are always allowed.

    A Telegram membership-check failure does not silently grant access.
    """

    if toolkits.is_admin(user_id):
        return True

    channel = await dbmain.get_bot_setting(
        "force_sub_channel"
    )

    if not channel:
        return True

    try:
        member = await bot.get_chat_member(
            channel,
            int(user_id),
        )

    except UserNotParticipant:
        return False

    except asyncio.CancelledError:
        raise

    except RPCError as exc:
        log.warning(
            "Force-subscription check failed: %s",
            _exception_name(exc),
        )

        return False

    if member.status in (
        enums.ChatMemberStatus.LEFT,
        enums.ChatMemberStatus.BANNED,
    ):
        return False

    if member.status == enums.ChatMemberStatus.RESTRICTED:
        return bool(
            getattr(member, "is_member", False)
        )

    return True


def take_pending(user_id):
    return PENDING.pop(
        int(user_id),
        None,
    )


async def _channel_link(bot, channel):
    try:
        chat = await bot.get_chat(channel)

        if chat.username:
            return "https://t.me/" + chat.username

        if chat.invite_link:
            return chat.invite_link

        invite = await bot.create_chat_invite_link(
            chat.id
        )

        return invite.invite_link

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.info(
            "Force-subscription invite unavailable: %s",
            _exception_name(exc),
        )

        return None


async def _force_sub_prompt(
    bot,
    user_id,
    urls,
    reporter,
):
    PENDING[int(user_id)] = tuple(urls)

    channel = await dbmain.get_bot_setting(
        "force_sub_channel"
    )

    link = None

    if channel:
        link = await _channel_link(
            bot,
            channel,
        )

    rows = []

    if link:
        rows.append(
            [
                InlineKeyboardButton(
                    "Join channel",
                    url=link,
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                "I joined, try again",
                callback_data="fs:retry",
            )
        ]
    )

    await reporter.finish(
        "🔒 Channel membership required\n\n"
        "Please join the required channel, then tap "
        "the button below to continue your download.",
        InlineKeyboardMarkup(rows),
    )


def cancel_job(job_id, user_id):
    """
    Cancel a running job belonging to the requesting user.

    The synchronous return value is used by handlers/callback.py.
    """

    job = JOBS.get(job_id)

    if job is None:
        return False

    if (
        job["user_id"] != int(user_id)
        and not toolkits.is_admin(user_id)
    ):
        return False

    if job.get("cancelled"):
        return False

    if job.get("finishing"):
        return False

    task = job.get("task")

    if task is None or task.done():
        return False

    job["cancelled"] = True

    task.cancel()

    return True


async def cancel_all():
    """
    Cancel all transfer jobs during application shutdown.
    """

    tasks = set()

    for job in list(JOBS.values()):
        task = job.get("task")

        if task is not None and not task.done():
            job["shutdown"] = True
            task.cancel()
            tasks.add(task)

    for task in list(_BACKGROUND_TASKS):
        if not task.done():
            task.cancel()
            tasks.add(task)

    if tasks:
        await asyncio.gather(
            *tasks,
            return_exceptions=True,
        )

    JOBS.clear()
    USER_JOB.clear()
    PENDING.clear()


def _cleanup_job_files(job_id):
    """
    Remove temporary downloads, incomplete files and thumbnails
    belonging only to the specified job.
    """

    prefix = str(job_id) + "_"

    try:
        entries = os.listdir(
            toolkits.TEMP_DIR
        )
    except OSError:
        return

    for entry in entries:
        if not entry.startswith(prefix):
            continue

        path = os.path.join(
            toolkits.TEMP_DIR,
            entry,
        )

        toolkits.remove_file(path)


def _background_done(task):
    _BACKGROUND_TASKS.discard(task)

    if task.cancelled():
        return

    try:
        error = task.exception()

    except asyncio.CancelledError:
        return

    except Exception as exc:
        log.warning(
            "Task inspection failed: %s",
            _exception_name(exc),
        )

        return

    if error is not None:
        log.warning(
            "Background task failed: %s",
            _exception_name(error),
        )


def _start_background(coroutine):
    task = asyncio.create_task(
        coroutine
    )

    _BACKGROUND_TASKS.add(task)

    task.add_done_callback(
        _background_done
    )

    return task


async def _remember_user(user):
    try:
        await dbmain.add_user(
            user.id,
            user.first_name or "",
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Could not save user information: %s",
            _exception_name(exc),
        )


async def _resolve(url):
    """
    Resolve a supported DiskWala or Terabox share link.

    Generic HTTP links are not passed to the direct downloader.
    """

    source = resolver.source_of(url)

    if source not in ("diskwala", "terabox"):
        raise JobError(
            "Unsupported link. Send a DiskWala or Terabox share link."
        )

    items = await resolver.resolve(url)

    if not isinstance(items, (list, tuple)):
        raise JobError(
            "The link did not return valid file information."
        )

    result = []

    for item in items:
        if not isinstance(item, dict):
            continue

        if not item.get("url"):
            continue

        entry = dict(item)

        entry["source"] = source

        reference = entry.get("ref")

        if isinstance(reference, dict):
            reference = dict(reference)
        else:
            reference = {}

        reference.setdefault(
            "share",
            url,
        )

        entry["ref"] = reference

        entry["name"] = _safe_filename(
            entry.get("name")
        )

        entry["size"] = _safe_int(
            entry.get("size")
        )

        result.append(entry)

    if not result:
        raise JobError(
            "No downloadable files were found in this link."
        )

    return result


async def _resolve_batch(urls, reporter):
    """
    Resolve every supplied share link in order.

    Resolution failures are recorded individually so that a broken
    link does not prevent the other links from being processed.
    """

    items = []
    errors = []

    count = len(urls)

    discovered_size = 0

    for index, url in enumerate(urls, 1):
        reporter.resolving(
            index=index,
            count=count,
            completed=index - 1,
            discovered_files=len(items),
            discovered_size=discovered_size,
        )

        try:
            resolved = await _resolve(url)

            for item in resolved:
                items.append(item)

                discovered_size += _safe_int(
                    item.get("size")
                )

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            reason = _safe_error(
                exc,
                "Resolving link",
            )

            errors.append(
                (f"Link {index}", reason)
            )

            log.info(
                "Link resolution failed: %s",
                _exception_name(exc),
            )

        reporter.resolving(
            index=index,
            count=count,
            completed=index,
            discovered_files=len(items),
            discovered_size=discovered_size,
        )

    return items, errors


async def _deliver(
    bot,
    chat_id,
    method,
    kwargs,
    progress,
    via_user,
):
    """
    Normal delivery:
        Bot uploads directly to the user's PM.

    Premium delivery:
        Premium user client uploads into the Log Channel.
        The bot copies that message to the user's PM.
    """

    if via_user:
        sender = core_client.get_user_client()

        target = await dbmain.get_bot_setting(
            "log_channel"
        )

        if sender is None or not target:
            raise JobError(
                "Premium delivery is unavailable. "
                "The administrator must check the string session "
                "and Log Channel."
            )

    else:
        sender = bot
        target = chat_id

    async def send():
        document = kwargs.get("document")

        if isinstance(document, RangeFile):
            document.seek(0)

        return await getattr(
            sender,
            method,
        )(
            target,
            progress=progress,
            **kwargs,
        )

    message = await _with_flood(
        send
    )

    if message is None:
        raise JobError(
            "Telegram did not complete the upload."
        )

    if via_user:
        copied = await _with_flood(
            lambda: bot.copy_message(
                chat_id,
                target,
                message.id,
            )
        )

        if copied is None:
            raise JobError(
                "The upload completed, but Telegram could not "
                "copy the file to your private chat."
            )

    return message


async def _send_preview(
    bot,
    chat_id,
    preview,
    name,
):
    """
    Send the optional HD or 4K preview selected in /usettings.

    Failure to send the preview does not fail the main delivery.
    """

    if not preview:
        return

    try:
        caption = "Preview: " + name

        photo_allowed = await asyncio.to_thread(
            toolkits.photo_ok,
            preview,
        )

        if photo_allowed:
            await _with_flood(
                lambda: bot.send_photo(
                    chat_id,
                    preview,
                    caption=caption,
                    parse_mode=PM,
                )
            )

        else:
            await _with_flood(
                lambda: bot.send_document(
                    chat_id,
                    preview,
                    caption=caption,
                    parse_mode=PM,
                    force_document=True,
                )
            )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.info(
            "Optional preview not delivered: %s",
            _exception_name(exc),
        )


async def _video_metadata(path):
    try:
        metadata = await asyncio.to_thread(
            toolkits.video_meta,
            path,
        )

        if not isinstance(metadata, dict):
            metadata = {}

        return {
            "duration": _safe_int(
                metadata.get("duration")
            ),
            "width": _safe_int(
                metadata.get("width")
            ),
            "height": _safe_int(
                metadata.get("height")
            ),
        }

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.info(
            "Video metadata unavailable: %s",
            _exception_name(exc),
        )

        return {
            "duration": 0,
            "width": 0,
            "height": 0,
        }


async def _audio_metadata(path):
    try:
        metadata = await asyncio.to_thread(
            toolkits.audio_meta,
            path,
        )

        if not isinstance(metadata, dict):
            metadata = {}

        return {
            "duration": _safe_int(
                metadata.get("duration")
            ),
            "performer": metadata.get(
                "performer"
            ),
            "title": metadata.get(
                "title"
            ),
        }

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.info(
            "Audio metadata unavailable: %s",
            _exception_name(exc),
        )

        return {
            "duration": 0,
            "performer": None,
            "title": None,
        }


THUMB_DIR = os.path.join(
    os.getcwd(),
    "thumbs",
)


def thumb_path(user_id):
    """
    Local file of a user's custom thumbnail (kept outside TEMP_DIR,
    which is cleaned at startup and shutdown).
    """

    return os.path.join(
        THUMB_DIR,
        str(int(user_id)) + ".jpg",
    )


async def store_thumbnail(bot, source, user_id):
    """
    Download a photo (a Message or a file_id), convert it to a
    Telegram thumbnail (JPEG, max 320 px, under 200 kB) and keep it
    as the user's thumbnail file.

    Returns the file path, or None when it fails.
    """

    final = thumb_path(user_id)
    raw = final + ".raw"

    try:
        os.makedirs(
            THUMB_DIR,
            exist_ok=True,
        )

        downloaded = await bot.download_media(
            source,
            file_name=raw,
        )

        if not downloaded:
            return None

        return await asyncio.to_thread(
            toolkits._shrink_jpeg,
            downloaded,
            final,
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.info(
            "Thumbnail save unavailable: %s",
            _exception_name(exc),
        )

        return None

    finally:
        toolkits.remove_file(raw)


async def user_thumbnail(bot, user_id):
    """
    Return the user's custom thumbnail file path, or None.

    When the local file is gone (restart or redeploy on a host with
    temporary disk), it is rebuilt from the file_id saved in MongoDB.
    """

    path = thumb_path(user_id)

    if os.path.isfile(path):
        return path

    try:
        file_id = await dbmain.get_thumbnail(
            user_id
        )

    except Exception as exc:
        log.info(
            "Thumbnail lookup failed: %s",
            _exception_name(exc),
        )

        return None

    if not file_id:
        return None

    return await store_thumbnail(
        bot,
        file_id,
        user_id,
    )


async def _prepare_thumbnails(
    path,
    duration,
    quality,
):
    try:
        result = await toolkits.make_thumbs(
            path,
            duration,
            quality,
        )

        if isinstance(result, dict):
            return {
                "thumb": result.get("thumb"),
                "preview": result.get("preview"),
            }

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.info(
            "Thumbnail generation unavailable: %s",
            _exception_name(exc),
        )

    return {
        "thumb": None,
        "preview": None,
    }


def _media_type(item, name):
    media = str(
        item.get("media") or ""
    ).strip().lower()

    if media == "photo":
        media = "image"

    if media in (
        "video",
        "audio",
        "image",
    ):
        return media

    detected = toolkits.media_type(
        name,
        item.get("content_type") or "",
    )

    if detected == "photo":
        return "image"

    if detected in (
        "video",
        "audio",
        "image",
    ):
        return detected

    return "document"


async def _send_whole(
    bot,
    chat_id,
    path,
    name,
    size,
    media,
    settings,
    reporter,
    file_index,
    file_count,
    via_user,
):
    thumbs = {
        "thumb": None,
        "preview": None,
    }

    reporter.phase(
        action="Uploading",
        name=name,
        file_index=file_index,
        file_count=file_count,
        total=size,
    )

    try:
        if media == "video":
            metadata = await _video_metadata(
                path
            )

            custom_thumb = settings.get(
                "thumb_path"
            )

            if (
                custom_thumb
                and os.path.isfile(custom_thumb)
            ):
                video_thumb = custom_thumb

            else:
                thumbs = await _prepare_thumbnails(
                    path,
                    metadata["duration"],
                    "normal",
                )

                video_thumb = thumbs["thumb"]

            if settings.get(
                "video_as_document",
                False,
            ):
                method = "send_document"

                kwargs = {
                    "document": path,
                    "thumb": video_thumb,
                    "force_document": True,
                }

            else:
                method = "send_video"

                kwargs = {
                    "video": path,
                    "duration": metadata["duration"],
                    "width": metadata["width"],
                    "height": metadata["height"],
                    "thumb": video_thumb,
                    "supports_streaming": True,
                }

        elif media == "audio":
            metadata = await _audio_metadata(
                path
            )

            method = "send_audio"

            kwargs = {
                "audio": path,
                "duration": metadata["duration"],
                "performer": metadata["performer"],
                "title": metadata["title"],
            }

        elif media == "image":
            photo_allowed = await asyncio.to_thread(
                toolkits.photo_ok,
                path,
            )

            if photo_allowed:
                method = "send_photo"

                kwargs = {
                    "photo": path,
                }

            else:
                method = "send_document"

                kwargs = {
                    "document": path,
                    "force_document": True,
                }

        else:
            method = "send_document"

            kwargs = {
                "document": path,
                "force_document": True,
            }

        if method != "send_photo":
            kwargs["file_name"] = name

        kwargs["caption"] = name
        kwargs["parse_mode"] = PM

        try:
            await _deliver(
                bot=bot,
                chat_id=chat_id,
                method=method,
                kwargs=kwargs,
                progress=reporter.update,
                via_user=via_user,
            )

        except RPCError as exc:
            error_name = _exception_name(exc)

            media_errors = {
                "MediaInvalid",
                "PhotoInvalidDimensions",
                "PhotoInvalid",
                "ImageProcessFailed",
                "VideoContentTypeInvalid",
                "VideoFileInvalid",
                "AudioContentTypeInvalid",
            }

            if (
                method == "send_document"
                or error_name not in media_errors
            ):
                raise

            reporter.phase(
                action="Uploading",
                name=name,
                file_index=file_index,
                file_count=file_count,
                total=size,
            )

            await _deliver(
                bot=bot,
                chat_id=chat_id,
                method="send_document",
                kwargs={
                    "document": path,
                    "file_name": name,
                    "caption": name,
                    "parse_mode": PM,
                    "force_document": True,
                },
                progress=reporter.update,
                via_user=via_user,
            )

        await reporter.update(
            size,
            size,
        )

        if thumbs.get("preview"):
            await _send_preview(
                bot,
                chat_id,
                thumbs["preview"],
                name,
            )

    finally:
        toolkits.drop_thumbs(
            thumbs
        )


async def _send_parts(
    bot,
    chat_id,
    path,
    name,
    size,
    part_limit,
    reporter,
    file_index,
    file_count,
    premium,
):
    if part_limit <= 0:
        raise JobError(
            "A valid Telegram upload limit is unavailable."
        )

    ranges = toolkits.part_ranges(
        size,
        part_limit,
    )

    count = len(ranges)

    if not count:
        raise JobError(
            "The file could not be split into uploadable parts."
        )

    for index, start, end in ranges:
        part_name = toolkits.part_name(
            name,
            index,
        )

        part_size = end - start + 1

        via_user = bool(
            premium
            and part_size > core_client.LIMIT_NORMAL
        )

        reporter.phase(
            action="Uploading",
            name=part_name,
            file_index=file_index,
            file_count=file_count,
            total=part_size,
            part_index=index,
            part_count=count,
        )

        with RangeFile(
            path,
            start,
            end,
            part_name,
        ) as handle:
            kwargs = {
                "document": handle,
                "file_name": part_name,
                "force_document": True,
                "caption": (
                    f"{name}\n"
                    f"Part {index}/{count}"
                ),
                "parse_mode": PM,
            }

            await _deliver(
                bot=bot,
                chat_id=chat_id,
                method="send_document",
                kwargs=kwargs,
                progress=reporter.update,
                via_user=via_user,
            )

        await reporter.update(
            part_size,
            part_size,
        )

    try:
        await _with_flood(
            lambda: bot.send_message(
                chat_id,
                (
                    f"✅ All {count} parts of {name} were sent.\n\n"
                    "Save every part in the same folder without "
                    "renaming them. Open the .001 file with "
                    "7-Zip or ZArchiver to join the parts."
                ),
                parse_mode=PM,
            )
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.info(
            "Split-file instructions unavailable: %s",
            _exception_name(exc),
        )


async def _send_file(
    bot,
    chat_id,
    path,
    name,
    size,
    item,
    settings,
    reporter,
    file_index,
    file_count,
):
    if size <= 0:
        raise JobError(
            "The downloaded file is empty."
        )

    media = _media_type(
        item,
        name,
    )

    if size <= core_client.LIMIT_NORMAL:
        await _send_whole(
            bot=bot,
            chat_id=chat_id,
            path=path,
            name=name,
            size=size,
            media=media,
            settings=settings,
            reporter=reporter,
            file_index=file_index,
            file_count=file_count,
            via_user=False,
        )

        return False

    limit, premium = await core_client.get_limit()

    if not premium:
        limit = core_client.LIMIT_NORMAL

    elif (
        core_client.get_user_client() is None
        or not await dbmain.get_bot_setting(
            "log_channel"
        )
    ):
        premium = False
        limit = core_client.LIMIT_NORMAL

    limit = max(
        core_client.LIMIT_NORMAL,
        _safe_int(limit),
    )

    if premium and size <= limit:
        await _send_whole(
            bot=bot,
            chat_id=chat_id,
            path=path,
            name=name,
            size=size,
            media=media,
            settings=settings,
            reporter=reporter,
            file_index=file_index,
            file_count=file_count,
            via_user=True,
        )

        return True

    await _send_parts(
        bot=bot,
        chat_id=chat_id,
        path=path,
        name=name,
        size=size,
        part_limit=limit,
        reporter=reporter,
        file_index=file_index,
        file_count=file_count,
        premium=premium,
    )

    return bool(premium)


async def _log_event(
    bot,
    user,
    name,
    size,
    via_user,
):
    """
    Record successful normal delivery in the configured Log Channel.

    Premium uploads are already present in the channel.
    """

    if via_user:
        return

    try:
        channel = await dbmain.get_bot_setting(
            "log_channel"
        )

        if not channel:
            return

        text = (
            "✅ File delivered\n\n"
            f"User ID: {user.id}\n"
            f"File: {name}\n"
            f"Size: {_human_size(size)}"
        )

        await bot.send_message(
            channel,
            text,
            parse_mode=PM,
            disable_web_page_preview=True,
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.debug(
            "Delivery log unavailable: %s",
            _exception_name(exc),
        )


async def _download_file(
    item,
    path,
    connections,
    reporter,
):
    """
    Use the existing downloader's public fetch interface.

    The downloader is responsible for ranged retries and preserving
    already downloaded bytes where supported.

    A compatibility refresh is retained for download engines that
    still raise LinkExpired to the caller.
    """

    current = dict(item)

    for attempt in range(2):
        try:
            written = await download.fetch(
                current,
                path,
                connections=connections,
                progress=reporter.update,
            )

            size = _safe_int(written)

            if not os.path.isfile(path):
                raise JobError(
                    "The download did not create a file."
                )

            actual = os.path.getsize(path)

            if actual <= 0:
                raise JobError(
                    "The downloaded file is empty."
                )

            if size and size != actual:
                raise JobError(
                    "The download was incomplete. "
                    "The file was not uploaded."
                )

            expected = _safe_int(
                current.get("size")
            )

            if expected and expected != actual:
                raise JobError(
                    "The downloaded file size does not match "
                    "the original. The file was not uploaded."
                )

            await reporter.update(
                actual,
                actual,
            )

            return current, actual

        except download.LinkExpired:
            if attempt == 1:
                raise JobError(
                    "The temporary download link expired "
                    "and could not be renewed."
                )

            fresh = await resolver.refresh_url(
                current
            )

            if (
                not isinstance(fresh, dict)
                or not fresh.get("url")
            ):
                raise JobError(
                    "The temporary download link expired "
                    "and could not be renewed."
                )

            old_size = _safe_int(
                current.get("size")
            )

            new_size = _safe_int(
                fresh.get("size")
            )

            if (
                old_size
                and new_size
                and old_size != new_size
            ):
                raise JobError(
                    "The source file changed during the download. "
                    "The incomplete file was not uploaded."
                )

            updated = dict(current)
            updated.update(fresh)

            updated["size"] = new_size or old_size

            updated["name"] = (
                current.get("name")
                or fresh.get("name")
                or "file"
            )

            current = updated

    raise JobError(
        "The download could not be completed."
    )


async def _handle_item(
    bot,
    user,
    chat_id,
    job_id,
    item,
    settings,
    reporter,
    file_index,
    file_count,
):
    name = _safe_filename(
        item.get("name")
    )

    path = toolkits.new_temp_path(
        job_id,
        name,
    )

    speed_mode = settings.get(
        "speed_mode",
        "max",
    )

    connections = download.SPEED_CONNECTIONS.get(
        speed_mode,
        16,
    )

    expected = _safe_int(
        item.get("size")
    )

    reporter.phase(
        action="Downloading",
        name=name,
        file_index=file_index,
        file_count=file_count,
        total=expected,
    )

    try:
        if expected and not toolkits.disk_fits(
            expected
        ):
            raise JobError(
                "The server does not have enough free disk space "
                "for this file."
            )

        current, size = await _download_file(
            item=item,
            path=path,
            connections=connections,
            reporter=reporter,
        )

        reporter.phase(
            action="Uploading",
            name=name,
            file_index=file_index,
            file_count=file_count,
            total=size,
        )

        via_user = await _send_file(
            bot=bot,
            chat_id=chat_id,
            path=path,
            name=name,
            size=size,
            item=current,
            settings=settings,
            reporter=reporter,
            file_index=file_index,
            file_count=file_count,
        )

        await _log_event(
            bot=bot,
            user=user,
            name=name,
            size=size,
            via_user=via_user,
        )

        return size

    finally:
        toolkits.remove_file(path)

        toolkits.remove_file(
            path + ".frame.jpg"
        )

        toolkits.remove_file(
            path + ".thumb.jpg"
        )


def _result_text(
    sent,
    total,
    delivered_bytes,
    errors,
    elapsed,
):
    if sent and not errors:
        lines = [
            "✅ Done",
            "",
            f"Files delivered: {sent}/{total}",
            "Total size: " + _human_size(
                delivered_bytes
            ),
            "Elapsed: " + _human_time(
                elapsed
            ),
        ]

    elif sent:
        lines = [
            "⚠️ Completed with errors",
            "",
            f"Files delivered: {sent}/{total}",
            "Total size: " + _human_size(
                delivered_bytes
            ),
            "Elapsed: " + _human_time(
                elapsed
            ),
        ]

    else:
        lines = [
            "❌ Failed",
            "",
            "No files were delivered.",
            "Elapsed: " + _human_time(
                elapsed
            ),
        ]

    if errors:
        lines.extend(
            [
                "",
                "Not completed:",
            ]
        )

        for name, reason in errors[:MAX_ERROR_LINES]:
            lines.append(
                "• "
                + str(name)[:120]
                + ": "
                + str(reason)[:230]
            )

        remaining = len(errors) - MAX_ERROR_LINES

        if remaining > 0:
            lines.append(
                f"• And {remaining} more."
            )

    return "\n".join(lines)[:MAX_STATUS_LENGTH]


async def _process(
    bot,
    user,
    chat_id,
    urls,
    job_id,
    reporter,
):
    await _remember_user(user)

    settings = await dbmain.get_user_settings(
        user.id
    )

    if not isinstance(settings, dict):
        settings = {}

    settings = {
        # Download speed is fixed at Max; it is no longer a user setting.
        "speed_mode": "max",
        "video_as_document": bool(
            settings.get(
                "video_as_document",
                False,
            )
        ),
        "thumb_path": await user_thumbnail(
            bot,
            user.id,
        ),
    }

    items, errors = await _resolve_batch(
        urls,
        reporter,
    )

    total = len(items)

    sent = 0
    delivered_bytes = 0

    for index, item in enumerate(items, 1):
        name = _safe_filename(
            item.get("name")
        )

        try:
            size = await _handle_item(
                bot=bot,
                user=user,
                chat_id=chat_id,
                job_id=job_id,
                item=item,
                settings=settings,
                reporter=reporter,
                file_index=index,
                file_count=total,
            )

            sent += 1
            delivered_bytes += size

            job = JOBS.get(job_id)

            if job is not None:
                job["sent"] = sent
                job["bytes"] = delivered_bytes

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            reason = _safe_error(
                exc,
                reporter.action,
            )

            errors.append(
                (
                    _display_name(name),
                    reason,
                )
            )

            log.warning(
                "File processing failed | stage=%s error=%s",
                reporter.action,
                _exception_name(exc),
            )

    return _result_text(
        sent=sent,
        total=total,
        delivered_bytes=delivered_bytes,
        errors=errors,
        elapsed=time.monotonic() - reporter.started,
    )


async def run_job(
    bot,
    user,
    chat_id,
    url,
):
    """
    Start one job for one or more share links.

    This remains compatible with the force-subscription retry
    callback, which passes its saved pending value as url.
    """

    if user is None:
        return

    user_id = int(user.id)

    if int(chat_id) != user_id:
        return

    urls = _normalise_urls(url)

    if not urls:
        try:
            await bot.send_message(
                chat_id,
                "Send a DiskWala or Terabox share link.",
                parse_mode=PM,
            )

        except RPCError:
            pass

        return

    if user_id in USER_JOB:
        try:
            await bot.send_message(
                chat_id,
                "You already have an active task. "
                "Wait for it to finish or tap Cancel.",
                parse_mode=PM,
            )

        except RPCError:
            pass

        return

    job_id = uuid.uuid4().hex[:16]

    job = {
        "user_id": user_id,
        "task": asyncio.current_task(),
        "cancelled": False,
        "shutdown": False,
        "finishing": False,
        "sent": 0,
        "bytes": 0,
    }

    JOBS[job_id] = job
    USER_JOB[user_id] = job_id

    reporter = _Reporter(
        bot=bot,
        chat_id=chat_id,
        job_id=job_id,
        link_count=len(urls),
    )

    try:
        await reporter.start()

        if not await is_member(
            bot,
            user_id,
        ):
            job["finishing"] = True

            await _force_sub_prompt(
                bot=bot,
                user_id=user_id,
                urls=urls,
                reporter=reporter,
            )

            return

        PENDING.pop(
            user_id,
            None,
        )

        if _slots.locked():
            reporter.set_queued(True)

        async with _slots:
            reporter.set_queued(False)

            result = await _process(
                bot=bot,
                user=user,
                chat_id=chat_id,
                urls=urls,
                job_id=job_id,
                reporter=reporter,
            )

        job["finishing"] = True

        await reporter.finish(
            result
        )

    except asyncio.CancelledError:
        if (
            job.get("cancelled")
            and not job.get("shutdown")
        ):
            job["finishing"] = True

            elapsed = _human_time(
                time.monotonic() - reporter.started
            )

            lines = [
                "🛑 Cancelled",
                "",
                "The active transfer was stopped.",
                f"Files already delivered: {job['sent']}",
                "Elapsed: " + elapsed,
            ]

            try:
                await reporter.finish(
                    "\n".join(lines)
                )

            except asyncio.CancelledError:
                raise

            except Exception as exc:
                log.debug(
                    "Cancellation status unavailable: %s",
                    _exception_name(exc),
                )

        else:
            raise

    except Exception as exc:
        job["finishing"] = True

        reason = _safe_error(
            exc,
            reporter.action,
        )

        log.warning(
            "User job failed | stage=%s error=%s",
            reporter.action,
            _exception_name(exc),
        )

        try:
            await reporter.finish(
                "❌ Failed\n\n" + reason
            )

        except asyncio.CancelledError:
            raise

        except Exception as edit_exc:
            log.debug(
                "Final failure status unavailable: %s",
                _exception_name(edit_exc),
            )

    finally:
        try:
            await reporter.stop()

        finally:
            JOBS.pop(
                job_id,
                None,
            )

            if USER_JOB.get(user_id) == job_id:
                USER_JOB.pop(
                    user_id,
                    None,
                )

            _cleanup_job_files(
                job_id
            )


async def _on_start(bot, message):
    user = message.from_user

    if user is None:
        return

    await _remember_user(
        user
    )

    from handlers import callback

    text, markup = callback.start_page(
        user,
        bot,
    )

    try:
        await message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=callback.START_PARSE,
            disable_web_page_preview=True,
        )

    except asyncio.CancelledError:
        raise

    except RPCError as exc:
        log.info(
            "Start message unavailable: %s",
            _exception_name(exc),
        )


async def _on_text(bot, message):
    user = message.from_user

    if user is None:
        return

    if message.chat.id != user.id:
        return

    if toolkits.is_admin(user.id):
        from handlers import callback

        if user.id in callback.WAIT:
            return

    urls = _extract_urls(
        message.text or ""
    )

    if not urls:
        try:
            await message.reply_text(
                "Send one or more DiskWala or Terabox share links.\n\n"
                "Use /settings for help.",
                parse_mode=PM,
            )

        except RPCError:
            pass

        return

    if user.id in USER_JOB:
        try:
            await message.reply_text(
                "You already have an active task. "
                "Wait for it to finish or tap Cancel.",
                parse_mode=PM,
            )

        except RPCError:
            pass

        return

    _start_background(
        run_job(
            bot,
            user,
            message.chat.id,
            tuple(urls),
        )
    )


def register(app):
    """
    Explicit registration used by bot.py.

    The controls directory continues to use the existing
    Pyrofork plugin registration mechanism.
    """

    app.add_handler(
        MessageHandler(
            _on_start,
            filters.command("start")
            & filters.private
            & filters.incoming,
        ),
        group=1,
    )

    app.add_handler(
        MessageHandler(
            _on_text,
            filters.private
            & filters.incoming
            & filters.text
            & ~filters.regex(r"^/"),
        ),
        group=1,
    )
