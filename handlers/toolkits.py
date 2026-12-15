"""
handlers/toolkits.py

Shared helpers:
- size formatting, filename cleaning, admin check
- progress text and the 5 second throttle
- split-size helpers
- extension to media type mapping
- temp directory constant, temp cleanup and free-disk check
- thumbnail helpers (ffmpeg if present, hachoir and Pillow otherwise)
- small health-check web server for Render and Koyeb
"""

import asyncio
import logging
import math
import os
import re
import shutil
import time

from aiohttp import web

from core import config

log = logging.getLogger("toolkits")

# ---------------------------------------------------------------------------
# Temp directory (defined only here)
# ---------------------------------------------------------------------------

TEMP_DIR = os.path.join(os.getcwd(), "tempdata")
DISK_MARGIN = 200 * 1024 * 1024  # 200 MiB safety margin


def ensure_temp_dir():
    os.makedirs(TEMP_DIR, exist_ok=True)
    return TEMP_DIR


def clean_temp_dir():
    """Delete everything inside TEMP_DIR. Used at startup and shutdown."""
    if not os.path.isdir(TEMP_DIR):
        ensure_temp_dir()
        return 0
    removed = 0
    for entry in os.listdir(TEMP_DIR):
        path = os.path.join(TEMP_DIR, entry)
        try:
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


def remove_file(path):
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def free_disk():
    ensure_temp_dir()
    return shutil.disk_usage(TEMP_DIR).free


def disk_fits(needed_bytes, margin=DISK_MARGIN):
    return free_disk() >= int(needed_bytes) + int(margin)


def new_temp_path(job_id, name):
    ensure_temp_dir()
    return os.path.join(TEMP_DIR, str(job_id) + "_" + clean_filename(name))


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def human_size(num):
    try:
        num = float(num)
    except (TypeError, ValueError):
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    idx = 0
    while num >= 1024 and idx < len(units) - 1:
        num /= 1024.0
        idx += 1
    if idx == 0:
        return str(int(num)) + " B"
    return "{:.2f} {}".format(num, units[idx])


def human_time(seconds):
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return "-"
    if seconds < 0:
        return "-"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "{}h {}m {}s".format(h, m, s)
    if m:
        return "{}m {}s".format(m, s)
    return "{}s".format(s)


_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def clean_filename(name, fallback="file"):
    name = str(name or "").strip()
    name = _BAD_CHARS.sub("_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    if len(name) > 200:
        root, ext = os.path.splitext(name)
        name = root[: 200 - len(ext)] + ext
    return name


def mask_secret(value):
    """Show only first 4 and last 4 characters."""
    if not value:
        return "not set"
    value = str(value)
    if len(value) <= 10:
        return "****"
    return value[:4] + "..." + value[-4:]


def is_admin(user_id):
    try:
        return int(user_id) == int(config.ADMIN_ID)
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Progress text and throttle
# ---------------------------------------------------------------------------

PROGRESS_INTERVAL = 5.0


class Throttle:
    """Allows an action at most once every interval seconds."""

    def __init__(self, interval=PROGRESS_INTERVAL):
        self.interval = interval
        self.last = 0.0

    def ready(self, force=False):
        now = time.monotonic()
        if force or now - self.last >= self.interval:
            self.last = now
            return True
        return False


class SpeedMeter:
    """Tracks speed over the whole transfer."""

    def __init__(self):
        self.start = time.monotonic()

    def stats(self, done, total):
        elapsed = max(time.monotonic() - self.start, 0.001)
        speed = done / elapsed
        eta = (total - done) / speed if speed > 0 and total else -1
        return speed, eta


def progress_bar(percent, width=12):
    filled = int(width * percent / 100)
    filled = max(0, min(width, filled))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def progress_text(action, name, done, total, speed, eta, position=""):
    percent = (done * 100.0 / total) if total else 0.0
    lines = []
    if position:
        lines.append("File " + position)
    lines.append(action + ": " + name)
    lines.append(progress_bar(percent) + " {:.1f}%".format(percent))
    lines.append(human_size(done) + " of " + human_size(total))
    lines.append("Speed: " + human_size(speed) + "/s")
    lines.append("ETA: " + human_time(eta))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Split helpers
# ---------------------------------------------------------------------------

def part_count(size, limit):
    if size <= 0:
        return 0
    return int(math.ceil(size / float(limit)))


def part_ranges(size, limit):
    """List of (index, start, end_inclusive). Never returns an empty part."""
    ranges = []
    start = 0
    index = 1
    while start < size:
        end = min(start + limit, size) - 1
        ranges.append((index, start, end))
        start = end + 1
        index += 1
    return ranges


def part_name(name, index):
    return "{}.{:03d}".format(name, index)


def join_help(name, count):
    first = part_name(name, 1)
    second = part_name(name, 2)
    return (
        "All " + str(count) + " parts of " + name + " are sent.\n\n"
        "How to join them:\n"
        "Windows: copy /b " + first + "+" + second + " " + name + "\n"
        "(add every part in order)\n"
        "Linux or Android terminal: cat " + name + ".* > " + name + "\n"
        "Or open the first part with ZArchiver or 7-Zip."
    )


# ---------------------------------------------------------------------------
# Media type mapping
# ---------------------------------------------------------------------------

VIDEO_EXT = ("mp4", "m4v", "mov", "webm", "mkv", "avi", "ts", "flv", "3gp")
AUDIO_EXT = ("mp3", "m4a", "aac", "flac", "wav", "ogg", "opus")
IMAGE_EXT = ("jpg", "jpeg", "png", "webp")

PHOTO_MAX_BYTES = 10 * 1024 * 1024
PHOTO_MAX_SIDES = 10000          # Telegram: width + height must not exceed 10000
PHOTO_MAX_RATIO = 20             # Telegram: ratio must be at most 20


def media_type(name, content_type=""):
    ext = os.path.splitext(str(name or ""))[1].lower().lstrip(".")
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in IMAGE_EXT:
        return "image"
    if ext:
        return "document"
    ctype = str(content_type or "").lower()
    if ctype.startswith("video/"):
        return "video"
    if ctype.startswith("audio/"):
        return "audio"
    if ctype in ("image/jpeg", "image/png", "image/webp"):
        return "image"
    return "document"


def photo_ok(path):
    """True when an image can be sent as a photo without losing quality."""
    try:
        if os.path.getsize(path) > PHOTO_MAX_BYTES:
            return False
        from PIL import Image
        with Image.open(path) as img:
            w, h = img.size
        if w <= 0 or h <= 0:
            return False
        if w + h > PHOTO_MAX_SIDES:
            return False
        if max(w, h) / float(min(w, h)) > PHOTO_MAX_RATIO:
            return False
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Thumbnails and metadata
# ---------------------------------------------------------------------------

THUMB_SIDE = 320
THUMB_MAX_BYTES = 200 * 1024
HD_SIZE = (1280, 720)
UHD_SIZE = (3840, 2160)


def has_ffmpeg():
    return shutil.which("ffmpeg") is not None


def video_meta(path):
    """Returns dict with duration, width, height using hachoir (pure Python)."""
    meta = {"duration": 0, "width": 0, "height": 0}
    try:
        from hachoir.metadata import extractMetadata
        from hachoir.parser import createParser
        parser = createParser(path)
        if parser is None:
            return meta
        with parser:
            data = extractMetadata(parser)
        if data is None:
            return meta
        if data.has("duration"):
            meta["duration"] = int(data.get("duration").total_seconds())
        if data.has("width"):
            meta["width"] = int(data.get("width"))
        if data.has("height"):
            meta["height"] = int(data.get("height"))
    except Exception:
        pass
    return meta


def audio_meta(path):
    """Returns dict with duration, title, performer when available."""
    meta = {"duration": 0, "title": None, "performer": None}
    try:
        from hachoir.metadata import extractMetadata
        from hachoir.parser import createParser
        parser = createParser(path)
        if parser is None:
            return meta
        with parser:
            data = extractMetadata(parser)
        if data is None:
            return meta
        if data.has("duration"):
            meta["duration"] = int(data.get("duration").total_seconds())
        if data.has("title"):
            meta["title"] = str(data.get("title"))
        if data.has("author"):
            meta["performer"] = str(data.get("author"))
        elif data.has("artist"):
            meta["performer"] = str(data.get("artist"))
    except Exception:
        pass
    return meta


async def _ffmpeg_frame(video_path, out_path, second, max_w, max_h):
    """Grab one frame, scale down to fit max_w x max_h, never upscale."""
    scale = (
        "scale='min({w},iw)':'min({h},ih)':force_original_aspect_ratio=decrease"
    ).format(w=max_w, h=max_h)
    args = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", str(max(0, int(second))),
        "-i", video_path,
        "-frames:v", "1",
        "-vf", scale,
        "-q:v", "2",
        out_path,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=120)
    except Exception:
        return None
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
        return out_path
    return None


def _shrink_jpeg(src, dst, side=THUMB_SIDE, max_bytes=THUMB_MAX_BYTES):
    """Make a JPEG with max side 320 px and under 200 kB."""
    try:
        from PIL import Image
        with Image.open(src) as img:
            img = img.convert("RGB")
            img.thumbnail((side, side))
            quality = 90
            while quality >= 30:
                img.save(dst, "JPEG", quality=quality, optimize=True)
                if os.path.getsize(dst) <= max_bytes:
                    return dst
                quality -= 10
    except Exception:
        pass
    remove_file(dst)
    return None


async def make_thumbs(video_path, duration, quality):
    """
    Returns dict: {"thumb": path or None, "preview": path or None}
    thumb   : small 320 px JPEG for the video
    preview : HD 1280x720 or 4K 3840x2160 image (only when ffmpeg exists)
    Without ffmpeg there is no frame grabbing, so thumb is None and Telegram
    shows its own default.
    """
    result = {"thumb": None, "preview": None}
    if not has_ffmpeg():
        return result

    second = int(duration * 0.10) if duration else 1
    base = video_path + ".frame"

    if quality == "4k":
        max_w, max_h = UHD_SIZE
    elif quality == "hd":
        max_w, max_h = HD_SIZE
    else:
        max_w, max_h = THUMB_SIDE, THUMB_SIDE

    frame = await _ffmpeg_frame(video_path, base + ".jpg", second, max_w, max_h)
    if frame is None and second > 1:
        frame = await _ffmpeg_frame(video_path, base + ".jpg", 1, max_w, max_h)
    if frame is None:
        return result

    thumb_path = video_path + ".thumb.jpg"
    result["thumb"] = await asyncio.to_thread(_shrink_jpeg, frame, thumb_path)

    if quality in ("hd", "4k"):
        result["preview"] = frame
    else:
        remove_file(frame)
    return result


def drop_thumbs(thumbs):
    if not thumbs:
        return
    for key in ("thumb", "preview"):
        remove_file(thumbs.get(key))


# ---------------------------------------------------------------------------
# Health-check web server
# ---------------------------------------------------------------------------

_runner = None


async def _health(request):
    return web.Response(text="OK")


async def start_web(port):
    global _runner
    app = web.Application()
    app.router.add_get("/", _health)
    app.router.add_get("/health", _health)
    _runner = web.AppRunner(app, access_log=None)
    await _runner.setup()
    site = web.TCPSite(_runner, "0.0.0.0", int(port))
    await site.start()
    log.info("Health server running on port %s", port)


async def stop_web():
    global _runner
    if _runner is not None:
        try:
            await _runner.cleanup()
        except Exception:
            pass
    _runner = None
