"""
DiskwalaV1 - HTTP Recovery V6

Single-file bot entry point.

Features:
- No bot_v4.py dependency
- HTTP 400 and 404 recovery
- HTTP 431 header recovery
- HTTP 520-524 retries
- Range request fallback
- Automatic DiskWala URL refresh
- Failed URL tracking
- Download URL prioritization
- Domain-specific cookie filtering
- Video metadata validation
- Video frame validation
- MongoDB integration
- Telegram bot integration
- Premium user support
- Render health-check server
- Graceful shutdown
"""

import asyncio
import hashlib
import importlib.abc
import importlib.util
import json
import logging
import math
import os
import shutil
import signal
import sys
import time
import types

from pathlib import Path
from urllib.parse import urlsplit


# ============================================================
# Module layout: core.* -> platform/*.py
# ============================================================
# The project code imports these modules as core.config,
# core.client and core.dbmain, and the files live in platform/:
#
#   core.config  -> platform/variables.py
#   core.client  -> platform/telegram.py
#   core.dbmain  -> platform/database.py
#
# platform/ must not be turned into a package and imported as
# "platform.*": a platform package next to bot.py would shadow the
# Python standard library "platform" module, which Pyrogram, aiohttp
# and Playwright all use. So the core.* names are mapped to the files
# here. Modules are still loaded lazily on their first import, in the
# same order as before, and no file or folder has to be renamed.

_CORE_FILES = {
    "core.config": "variables.py",
    "core.client": "telegram.py",
    "core.dbmain": "database.py",
}

_PLATFORM_DIR = Path(__file__).resolve().parent / "platform"


class _CoreFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        filename = _CORE_FILES.get(fullname)

        if filename is None:
            return None

        return importlib.util.spec_from_file_location(
            fullname,
            _PLATFORM_DIR / filename,
        )


def _install_core_alias():
    package = types.ModuleType("core")
    package.__path__ = []

    sys.modules["core"] = package

    if not any(
        isinstance(finder, _CoreFinder)
        for finder in sys.meta_path
    ):
        sys.meta_path.insert(0, _CoreFinder())


_install_core_alias()


# ============================================================
# Event loop
# ============================================================

# Create the event loop before importing project modules.

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

log = logging.getLogger("diskwala")


# ============================================================
# Configuration
# ============================================================

VERSION = "6.0"

HTTP_RECOVERY_VERSION = VERSION

MAX_REFRESH_ATTEMPTS = 3

REFRESH_DELAYS = (1, 3, 6)

HTTP_RETRY_CODES = {
    520,
    521,
    522,
    523,
    524,
}

VIDEO_EXTENSIONS = {
    ".mp4",
    ".mkv",
    ".webm",
    ".avi",
    ".mov",
    ".m4v",
    ".3gp",
    ".flv",
    ".wmv",
    ".mpeg",
    ".mpg",
    ".ts",
    ".m2ts",
}

MEDIA_EXTENSIONS = tuple(VIDEO_EXTENSIONS) + (
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".wav",
    ".flac",
    ".zip",
    ".rar",
    ".7z",
    ".pdf",
)

VIDEO_FORMATS = (
    "mov,mp4,m4a,3gp,3g2,mj2,"
    "matroska,webm,avi,mpegts,mpeg,"
    "flv,asf,ogg"
)

REJECTED_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".css",
    ".js",
    ".html",
    ".htm",
    ".json",
    ".m3u8",
    ".mpd",
)

REJECTED_PATHS = (
    "/thumbnail/",
    "/thumbnails/",
    "/poster/",
    "/advertisement/",
    "/analytics/",
)


# ============================================================
# General helpers
# ============================================================

def safe_size(value):
    try:
        return max(0, int(value or 0))

    except (
        ValueError,
        TypeError,
        OverflowError,
    ):
        return 0


def safe_host(url):
    try:
        return urlsplit(
            str(url)
        ).hostname or "unknown"

    except (ValueError, TypeError):
        return "unknown"


def origin_only(url):
    try:
        parsed = urlsplit(str(url))

        if parsed.scheme not in ("http", "https"):
            return ""

        if not parsed.hostname:
            return ""

        if (
            parsed.username is not None
            or parsed.password is not None
        ):
            return ""

        return f"{parsed.scheme}://{parsed.netloc}"

    except (ValueError, TypeError):
        return ""


def is_diskwala(item):
    if not isinstance(item, dict):
        return False

    source = str(
        item.get("source") or ""
    ).lower()

    reference = item.get("ref") or {}

    return (
        source == "diskwala"
        and isinstance(reference, dict)
        and bool(reference.get("share"))
    )


def request_fingerprint(item):
    """
    Identify a URL and headers without logging sensitive values.
    """

    headers = {
        str(key).lower(): str(value)
        for key, value in (
            item.get("headers") or {}
        ).items()
    }

    data = json.dumps(
        {
            "url": str(item.get("url") or ""),
            "headers": headers,
        },
        sort_keys=True,
        ensure_ascii=True,
    )

    return hashlib.sha256(
        data.encode("utf-8")
    ).hexdigest()


def video_expected(item):
    name = str(item.get("name") or "")

    extension = Path(name).suffix.lower()

    media = str(
        item.get("media") or ""
    ).lower()

    content_type = str(
        item.get("content_type") or ""
    ).lower()

    return (
        extension in VIDEO_EXTENSIONS
        or media == "video"
        or content_type.startswith("video/")
    )


# ============================================================
# Cookie filtering
# ============================================================

def filter_download_cookies(cookies, direct_url):
    """
    Only use cookies applicable to the download destination.
    """

    try:
        parsed = urlsplit(str(direct_url))

        hostname = (
            parsed.hostname or ""
        ).lower().rstrip(".")

        request_path = parsed.path or "/"

        secure = parsed.scheme == "https"

    except (ValueError, TypeError):
        return []

    if not hostname:
        return []

    result = []
    seen = set()

    now = time.time()

    for cookie in cookies or []:

        if not isinstance(cookie, dict):
            continue

        name = str(
            cookie.get("name") or ""
        ).strip()

        value = str(
            cookie.get("value") or ""
        )

        domain = str(
            cookie.get("domain") or ""
        ).lower().rstrip(".")

        path = str(
            cookie.get("path") or "/"
        )

        if not name or not value or not domain:
            continue

        if any(
            char in name or char in value
            for char in ("\r", "\n", ";")
        ):
            continue

        if cookie.get("secure") and not secure:
            continue

        if domain.startswith("."):
            base = domain.lstrip(".")

            if not base:
                continue

            if not (
                hostname == base
                or hostname.endswith("." + base)
            ):
                continue

        elif hostname != domain:
            continue

        if not (
            request_path == path
            or (
                request_path.startswith(path)
                and (
                    path.endswith("/")
                    or request_path[len(path):].startswith("/")
                )
            )
        ):
            continue

        try:
            expires = float(
                cookie.get("expires", -1)
            )

            if expires > 0 and expires <= now:
                continue

        except (ValueError, TypeError):
            continue

        identity = (
            name,
            domain,
            path,
        )

        if identity in seen:
            continue

        seen.add(identity)
        result.append(cookie)

    result.sort(
        key=lambda item: len(
            item.get("path") or "/"
        ),
        reverse=True,
    )

    return result


# ============================================================
# Header management
# ============================================================

def header_size(headers):
    total = 0

    for key, value in (headers or {}).items():
        total += len(
            str(key).encode("utf-8")
        )

        total += len(
            str(value).encode("utf-8")
        )

        total += 4

    return total


def reduced_headers(headers, keep_cookies=True):
    """
    Reduce optional headers without changing signed URLs.
    """

    result = {
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }

    for key, value in (headers or {}).items():

        if value is None:
            continue

        key = str(key).strip()
        value = str(value).strip()

        if not key or not value:
            continue

        if any(
            character in key or character in value
            for character in ("\r", "\n")
        ):
            continue

        lower = key.lower()

        if lower == "user-agent":
            if len(value) <= 512:
                result["User-Agent"] = value

        elif lower == "cookie":
            if keep_cookies:
                result["Cookie"] = value

        elif lower == "referer":
            origin = origin_only(value)

            if origin:
                result["Referer"] = origin + "/"

        elif lower == "origin":
            origin = origin_only(value)

            if origin:
                result["Origin"] = origin

        elif lower == "authorization":
            result["Authorization"] = value

        elif lower == "x-api-key":
            result["X-API-Key"] = value

    return result


def header_profiles(headers):
    original = dict(headers or {})

    profiles = [
        ("normal", original),
    ]

    candidates = [
        (
            "reduced",
            reduced_headers(
                original,
                keep_cookies=True,
            ),
        ),
        (
            "without-cookies",
            reduced_headers(
                original,
                keep_cookies=False,
            ),
        ),
    ]

    minimal = {
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }

    for key, value in original.items():
        if str(key).lower() in {
            "authorization",
            "x-api-key",
        }:
            minimal[key] = value

    candidates.append(
        ("minimal", minimal)
    )

    for name, candidate in candidates:

        if any(
            candidate == existing
            for _, existing in profiles
        ):
            continue

        profiles.append(
            (name, candidate)
        )

    return profiles


# ============================================================
# Download URL validation
# ============================================================

def valid_download_url(value, resolver):
    if not isinstance(value, str):
        return False

    value = value.strip()

    if not value:
        return False

    try:
        parsed = urlsplit(value)

        if parsed.scheme not in (
            "http",
            "https",
        ):
            return False

        if not parsed.hostname:
            return False

        if (
            parsed.username is not None
            or parsed.password is not None
        ):
            return False

        if "\\" in value:
            return False

        if any(ord(char) < 32 for char in value):
            return False

        # Check malformed port numbers.
        _ = parsed.port

        path = parsed.path.lower()

        if path.endswith(REJECTED_EXTENSIONS):
            return False

        if any(
            part in path
            for part in REJECTED_PATHS
        ):
            return False

        if resolver._is_temp_info_url(value):
            return False

        return True

    except (
        ValueError,
        TypeError,
        AttributeError,
    ):
        return False


# ============================================================
# Download URL selection
# ============================================================

def find_best_download_url(payload, resolver):
    """
    Prefer explicit download URLs over generic metadata URLs.
    """

    try:
        nodes = [
            node
            for node in resolver._walk(payload)
            if isinstance(node, dict)
        ]

    except (
        ValueError,
        TypeError,
        AttributeError,
    ):
        return None

    explicit_keys = (
        "download_url",
        "downloadUrl",
        "downloadURL",
        "download_link",
        "downloadLink",
        "direct_download_url",
        "directDownloadUrl",
        "direct_url",
        "directUrl",
        "direct_link",
        "directLink",
    )

    file_keys = (
        "file_url",
        "fileUrl",
        "file_link",
        "fileLink",
        "media_url",
        "mediaUrl",
    )

    stream_keys = (
        "stream_url",
        "streamUrl",
        "stream_link",
        "streamLink",
    )

    file_nodes = []

    for node in nodes:

        for key in (
            "fileInfo",
            "file_info",
            "file",
        ):
            child = node.get(key)

            if isinstance(child, dict):
                file_nodes.append(child)

    # Priority 1: explicit download URL.

    for node in file_nodes + nodes:
        for key in explicit_keys:

            value = node.get(key)

            if valid_download_url(value, resolver):
                log.info(
                    "Selected download field=%s host=%s",
                    key,
                    safe_host(value),
                )

                return value.strip()

    # Priority 2: direct file URL.

    for node in file_nodes + nodes:
        for key in file_keys:

            value = node.get(key)

            if valid_download_url(value, resolver):
                log.info(
                    "Selected file field=%s host=%s",
                    key,
                    safe_host(value),
                )

                return value.strip()

    # Priority 3: fileInfo.url.

    for node in file_nodes:

        value = node.get("url")

        if valid_download_url(value, resolver):
            log.info(
                "Selected file metadata URL host=%s",
                safe_host(value),
            )

            return value.strip()

    # Priority 4: recognizable file links.

    for node in nodes:

        for key in (
            "url",
            "link",
            "src",
        ):
            value = node.get(key)

            if not valid_download_url(
                value,
                resolver,
            ):
                continue

            path = urlsplit(
                value.strip()
            ).path.lower()

            if path.endswith(MEDIA_EXTENSIONS):
                return value.strip()

            if "/download/" in path:
                return value.strip()

            has_name = (
                node.get("name")
                or node.get("filename")
                or node.get("fileName")
            )

            has_metadata = (
                node.get("size")
                or node.get("fileSize")
                or node.get("mimeType")
            )

            if has_name and has_metadata:
                return value.strip()

    # Priority 5: explicit streaming file URL.

    for node in nodes:
        for key in stream_keys:

            value = node.get(key)

            if valid_download_url(value, resolver):
                return value.strip()

    return None


# ============================================================
# Video validation
# ============================================================

async def run_media_command(arguments, timeout):
    process = None

    try:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

        stdout, _ = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout,
        )

        return process.returncode, stdout

    finally:
        if (
            process is not None
            and process.returncode is None
        ):
            try:
                process.kill()

            except ProcessLookupError:
                pass

            await process.wait()


async def validate_video(path, download):
    """
    Validate video metadata and decode an actual frame.
    """

    if not os.path.isfile(path):
        raise download.DownloadError(
            "The downloaded video was not found."
        )

    size = os.path.getsize(path)

    if size <= 0:
        raise download.DownloadError(
            "The downloaded video is empty."
        )

    if not shutil.which("ffprobe"):
        raise download.DownloadError(
            "FFprobe is not installed."
        )

    if not shutil.which("ffmpeg"):
        raise download.DownloadError(
            "FFmpeg is not installed."
        )

    try:
        with open(path, "rb") as file:
            beginning = file.read(4096)

        beginning = beginning.lstrip().lower()

        if beginning.startswith(
            (
                b"<!doctype html",
                b"<html",
                b"<head",
                b"<body",
                b"<?xml",
                b'{"error"',
                b'{"message"',
            )
        ):
            raise download.DownloadError(
                "The server returned an error page "
                "instead of a video."
            )

        code, output = await run_media_command(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                VIDEO_FORMATS,
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                os.path.abspath(path),
            ],
            timeout=45,
        )

        if code != 0 or not output:
            raise download.DownloadError(
                "The downloaded video is invalid "
                "or corrupted."
            )

        metadata = json.loads(
            output.decode(
                "utf-8",
                errors="replace",
            )
        )

        streams = metadata.get("streams") or []

        video_streams = [
            stream
            for stream in streams
            if (
                stream.get("codec_type") == "video"
                and not (
                    stream.get("disposition") or {}
                ).get("attached_pic")
            )
        ]

        if not video_streams:
            raise download.DownloadError(
                "No playable video stream was found."
            )

        stream = video_streams[0]

        width = safe_size(
            stream.get("width")
        )

        height = safe_size(
            stream.get("height")
        )

        if width <= 0 or height <= 0:
            raise download.DownloadError(
                "Invalid video resolution."
            )

        format_info = metadata.get("format") or {}

        duration = 0.0

        for value in (
            format_info.get("duration"),
            stream.get("duration"),
        ):
            try:
                candidate = float(value)

                if (
                    math.isfinite(candidate)
                    and candidate > 0
                ):
                    duration = candidate
                    break

            except (ValueError, TypeError):
                continue

        if duration <= 0:
            raise download.DownloadError(
                "The video duration could not be verified."
            )

        stream_index = safe_size(
            stream.get("index")
        )

        code, frame = await run_media_command(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                VIDEO_FORMATS,
                "-i",
                os.path.abspath(path),
                "-map",
                f"0:{stream_index}",
                "-frames:v",
                "1",
                "-vf",
                "scale=32:32",
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            timeout=60,
        )

        if code != 0 or len(frame) != 32 * 32 * 3:
            raise download.DownloadError(
                "The downloaded video could not "
                "be decoded."
            )

        log.info(
            "VIDEO VALIDATION PASSED | "
            "bytes=%d duration=%.2f "
            "resolution=%dx%d codec=%s",
            size,
            duration,
            width,
            height,
            stream.get("codec_name", "unknown"),
        )

    except asyncio.CancelledError:
        raise

    except asyncio.TimeoutError as exc:
        raise download.DownloadError(
            "Video validation timed out."
        ) from exc

    except download.DownloadError:
        raise

    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
    ) as exc:
        raise download.DownloadError(
            "Unable to validate the downloaded video."
        ) from exc


# ============================================================
# Downloaded file validation
# ============================================================

async def verify_download(
    item,
    dest,
    written,
    download,
):
    if not os.path.isfile(dest):
        raise download.DownloadError(
            "The downloaded file does not exist."
        )

    actual_size = os.path.getsize(dest)

    if actual_size <= 0:
        raise download.DownloadError(
            "The downloaded file is empty."
        )

    if actual_size != written:
        raise download.DownloadError(
            "Downloaded byte count verification failed."
        )

    expected = safe_size(
        item.get("size")
    )

    if expected and expected != actual_size:
        raise download.DownloadError(
            "The downloaded file size does not match "
            "the original file."
        )

    if video_expected(item):
        log.info(
            "Starting video validation..."
        )

        await validate_video(
            dest,
            download,
        )

    log.info(
        "Download verification passed | bytes=%d",
        actual_size,
    )

    return actual_size


# ============================================================
# Direct single-connection download
# ============================================================

async def direct_download(
    item,
    dest,
    progress,
    download,
    toolkits,
):
    """
    Download without sending a separate probe request.

    Uses the existing downloader's connection, DNS,
    redirect and disk-space protections.
    """

    url = item.get("url")

    if not url:
        raise download.DownloadError(
            "The download URL is missing."
        )

    download._check_url(url)

    headers = download._clean_headers(
        item.get("headers") or {}
    )

    size = safe_size(
        item.get("size")
    )

    if size and not toolkits.disk_fits(size):
        raise download.DownloadError(
            "The server does not have enough disk space."
        )

    state = download._State(
        size,
        progress,
    )

    log.info(
        "Direct download | host=%s size=%d",
        safe_host(url),
        size,
    )

    toolkits.remove_file(dest)

    try:
        async with download._session(
            limit=2
        ) as session:

            await download._single(
                session,
                url,
                headers,
                dest,
                size,
                False,
                state,
            )

    except asyncio.CancelledError:
        raise

    except download._Blocked as exc:
        raise download._expired_or_limited(
            exc.status
        ) from exc

    except download._BadRequest as exc:
        raise download.LinkExpired(
            "DiskWala rejected the download URL "
            "(HTTP 400)."
        ) from exc

    except download._Retry as exc:
        raise download.DownloadError(
            "The download server is temporarily unavailable."
        ) from exc

    except download._NoRange as exc:
        raise download.DownloadError(
            "The download server rejected the request."
        ) from exc

    except download.DownloadError:
        raise

    except (
        download.aiohttp.ClientError,
        asyncio.TimeoutError,
    ) as exc:
        raise download._net_error(exc) from exc

    except OSError as exc:
        raise download.DownloadError(
            "Unable to save the downloaded file."
        ) from exc

    if not os.path.isfile(dest):
        raise download.DownloadError(
            "The downloaded file was not created."
        )

    written = os.path.getsize(dest)

    expected = safe_size(
        state.total or size
    )

    if written <= 0:
        raise download.DownloadError(
            "The downloaded file is empty."
        )

    if expected and written != expected:
        raise download.DownloadError(
            "The download is incomplete."
        )

    if written != state.done:
        raise download.DownloadError(
            "Downloaded byte count mismatch."
        )

    state.total = written
    state.done = written

    await state.report()

    return written


# ============================================================
# DiskWala URL refresh
# ============================================================

async def refresh_diskwala_item(
    item,
    resolver,
    download,
):
    if not is_diskwala(item):
        return None

    try:
        fresh = await resolver.refresh_url(
            item
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "URL refresh failed | error=%s",
            type(exc).__name__,
        )

        return None

    if not isinstance(fresh, dict):
        log.warning(
            "Resolver returned no fresh download information."
        )

        return None

    url = fresh.get("url")

    if not valid_download_url(url, resolver):
        log.warning(
            "Resolver returned an invalid download URL."
        )

        return None

    try:
        download._check_url(url)

    except download.DownloadError:
        log.warning(
            "Refreshed URL failed safety validation."
        )

        return None

    old_size = safe_size(
        item.get("size")
    )

    new_size = safe_size(
        fresh.get("size")
    )

    if (
        old_size
        and new_size
        and old_size != new_size
    ):
        log.warning(
            "Refreshed file size mismatch | "
            "original=%d refreshed=%d",
            old_size,
            new_size,
        )

        return None

    updated = dict(item)

    updated.update(fresh)

    updated["url"] = url.strip()

    updated["source"] = "diskwala"

    updated["ref"] = dict(
        item.get("ref") or {}
    )

    updated["headers"] = dict(
        fresh.get("headers") or {}
    )

    updated["size"] = new_size or old_size

    # Keep the original filename when available.

    if item.get("name"):
        updated["name"] = item["name"]

    if video_expected(item):
        updated["media"] = "video"

    log.info(
        "URL refresh completed | "
        "host=%s changed_url=%s "
        "changed_headers=%s",
        safe_host(updated["url"]),
        item.get("url") != updated["url"],
        (item.get("headers") or {})
        != updated["headers"],
    )

    return updated


# ============================================================
# HTTP Recovery V6
# ============================================================

def install_http_recovery(
    download,
    resolver,
    toolkits,
):
    """
    Install all recovery functionality in one place.
    """

    if getattr(
        download,
        "_http_recovery_v6",
        False,
    ):
        return

    original_check_status = download._check_status

    original_fetch = download.fetch

    original_build_item = resolver._build_item

    original_find_url = resolver._find_url

    download.RETRY_STATUSES.update(
        HTTP_RETRY_CODES
    )

    # --------------------------------------------------------
    # Custom HTTP errors
    # --------------------------------------------------------

    class HeadersTooLarge(
        download.DownloadError
    ):
        pass

    class FileNotFoundHTTP(
        download.DownloadError
    ):
        pass

    # --------------------------------------------------------
    # HTTP status handling
    # --------------------------------------------------------

    def improved_check_status(
        response,
        ranged=False,
    ):
        status = response.status

        if status == 431:
            log.warning(
                "HTTP 431 detected | ranged=%s",
                ranged,
            )

            raise HeadersTooLarge(
                "The server rejected oversized "
                "request headers (HTTP 431)."
            )

        if status == 404:
            log.warning(
                "HTTP 404 detected | ranged=%s",
                ranged,
            )

            if ranged:
                raise download._NoRange()

            raise FileNotFoundHTTP(
                "The requested file was not found "
                "(HTTP 404)."
            )

        if status == 520 and ranged:
            log.warning(
                "HTTP 520 Range request rejected. "
                "Switching to normal GET."
            )

            raise download._NoRange()

        if status in HTTP_RETRY_CODES:
            log.warning(
                "Upstream HTTP %d | ranged=%s",
                status,
                ranged,
            )

        return original_check_status(
            response,
            ranged=ranged,
        )

    download._check_status = improved_check_status

    # --------------------------------------------------------
    # Improved download URL selection
    # --------------------------------------------------------

    def improved_find_url(payload):
        selected = find_best_download_url(
            payload,
            resolver,
        )

        if selected:
            return selected

        try:
            fallback = original_find_url(payload)

            if valid_download_url(
                fallback,
                resolver,
            ):
                return fallback.strip()

        except (
            ValueError,
            TypeError,
            AttributeError,
        ):
            pass

        return None

    resolver._find_url = improved_find_url

    # --------------------------------------------------------
    # Cookie and header filtering
    # --------------------------------------------------------

    def improved_build_item(
        share_url,
        payload,
        direct_url,
        response_headers=None,
        cookies=None,
    ):
        filtered = filter_download_cookies(
            cookies,
            direct_url,
        )

        if not isinstance(payload, dict):
            payload = {}

        item = original_build_item(
            share_url=share_url,
            payload=payload,
            direct_url=direct_url,
            response_headers={},
            cookies=filtered,
        )

        headers = dict(
            item.get("headers") or {}
        )

        share_origin = origin_only(
            share_url
        )

        download_origin = origin_only(
            direct_url
        )

        if share_origin:
            headers["Origin"] = share_origin

            if (
                share_origin != download_origin
                or len(str(share_url)) > 1024
            ):
                headers["Referer"] = (
                    share_origin + "/"
                )

        headers["Accept-Encoding"] = "identity"

        item["headers"] = headers

        log.info(
            "Item resolved | "
            "host=%s browser_cookies=%d "
            "applicable_cookies=%d "
            "header_bytes=%d",
            safe_host(direct_url),
            len(cookies or []),
            len(filtered),
            header_size(headers),
        )

        return item

    resolver._build_item = improved_build_item

    # --------------------------------------------------------
    # Download using available header profiles
    # --------------------------------------------------------

    async def fetch_with_profiles(
        item,
        dest,
        connections,
        progress,
        direct=False,
    ):
        profiles = header_profiles(
            item.get("headers") or {}
        )

        if not is_diskwala(item):
            profiles = profiles[:1]

        for index, profile in enumerate(profiles):

            profile_name, headers = profile

            current = dict(item)

            current["headers"] = dict(headers)

            log.info(
                "Download profile=%s | "
                "direct=%s connections=%s "
                "header_bytes=%d",
                profile_name,
                direct,
                1 if direct else connections,
                header_size(headers),
            )

            try:
                if index > 0:
                    toolkits.remove_file(dest)

                    await asyncio.sleep(1)

                if direct:
                    written = await direct_download(
                        current,
                        dest,
                        progress,
                        download,
                        toolkits,
                    )

                else:
                    written = await original_fetch(
                        current,
                        dest,
                        connections if index == 0 else 1,
                        progress,
                    )

                written = await verify_download(
                    current,
                    dest,
                    written,
                    download,
                )

                item["headers"] = dict(headers)

                log.info(
                    "Download successful | "
                    "profile=%s bytes=%d",
                    profile_name,
                    written,
                )

                return written

            except asyncio.CancelledError:
                raise

            except HeadersTooLarge:
                log.warning(
                    "HTTP 431 | profile=%s rejected.",
                    profile_name,
                )

                toolkits.remove_file(dest)

                continue

        raise download.DownloadError(
            "The download server continues to reject "
            "request headers (HTTP 431)."
        )

    # --------------------------------------------------------
    # Main recovery download function
    # --------------------------------------------------------

    # ========================================================
    # DISKWALA RECOVERY ENGINE V10
    # ========================================================

    def v10_error_code(exc):
        """
        Extract a safe error category without exposing
        signed URLs, cookies or authentication data.
        """

        import re

        if isinstance(exc, FileNotFoundHTTP):
            return "HTTP_404"

        if isinstance(exc, download._BadRequest):
            return "HTTP_400"

        if isinstance(exc, HeadersTooLarge):
            return "HTTP_431"

        current_error = exc
        visited = set()

        while (
            current_error is not None
            and id(current_error) not in visited
        ):
            visited.add(id(current_error))

            status = getattr(
                current_error,
                "status",
                None,
            )

            if (
                isinstance(status, int)
                and 100 <= status <= 599
            ):
                return f"HTTP_{status}"

            message = str(current_error).lower()

            if (
                "file size" in message
                or "size mismatch" in message
                or "size conflict" in message
                or "byte count" in message
            ):
                return "SIZE_MISMATCH"

            if (
                "incomplete" in message
                or "truncated" in message
            ):
                return "INCOMPLETE_FILE"

            if (
                "empty file" in message
                or "file is empty" in message
            ):
                return "EMPTY_FILE"

            match = re.search(
                r"\bhttp\s*[:(=-]?\s*(\d{3})\b",
                message,
            )

            if match:
                return "HTTP_" + match.group(1)

            if (
                "disk space" in message
                or "disk is full" in message
            ):
                return "NO_DISK_SPACE"

            if (
                "rate limit" in message
                or "too many requests" in message
            ):
                return "HTTP_429"

            if (
                "web page" in message
                or "error page" in message
                or "html" in message
            ):
                return "HTML_RESPONSE"

            if (
                "invalid video" in message
                or "video validation" in message
                or "video stream" in message
            ):
                return "INVALID_VIDEO"

            if (
                isinstance(current_error, TimeoutError)
                or "timed out" in message
                or "timeout" in message
            ):
                return "TIMEOUT"

            current_error = (
                current_error.__cause__
                or current_error.__context__
            )

        if isinstance(exc, download.LinkExpired):
            return "LINK_REJECTED"

        return "DOWNLOAD_FAILED"


    def v10_error_message(code):
        """
        Friendly Telegram error messages.

        Do not include an error emoji here.
        The Telegram uploader adds it automatically.
        """

        messages = {
            "HTTP_204": (
                "DiskWala returned no file data "
                "(HTTP 204)."
            ),

            "HTTP_205": (
                "DiskWala returned an empty response "
                "(HTTP 205)."
            ),

            "HTTP_400": (
                "The download server rejected the "
                "file request (HTTP 400)."
            ),

            "HTTP_401": (
                "This file requires authentication "
                "(HTTP 401)."
            ),

            "HTTP_403": (
                "Access to the requested file was "
                "denied (HTTP 403). Please check "
                "the original share permissions."
            ),

            "HTTP_404": (
                "The download server could not find "
                "the requested file (HTTP 404)."
            ),

            "HTTP_408": (
                "The file server timed out "
                "(HTTP 408). Please try again."
            ),

            "HTTP_410": (
                "This file is no longer available "
                "(HTTP 410)."
            ),

            "HTTP_416": (
                "The download server rejected the "
                "requested file range (HTTP 416)."
            ),

            "HTTP_429": (
                "DiskWala is temporarily limiting "
                "downloads (HTTP 429). Please wait "
                "before trying again."
            ),

            "HTTP_431": (
                "The download server rejected "
                "the request headers (HTTP 431)."
            ),

            "HTTP_500": (
                "DiskWala returned an internal "
                "server error (HTTP 500)."
            ),

            "HTTP_502": (
                "The download gateway is "
                "unavailable (HTTP 502)."
            ),

            "HTTP_503": (
                "The download server is temporarily "
                "unavailable (HTTP 503)."
            ),

            "HTTP_504": (
                "The download gateway timed out "
                "(HTTP 504)."
            ),

            "HTTP_520": (
                "The download server returned "
                "an upstream error (HTTP 520)."
            ),

            "HTTP_521": (
                "The download server is offline "
                "(HTTP 521)."
            ),

            "HTTP_522": (
                "The connection to the download "
                "server timed out (HTTP 522)."
            ),

            "HTTP_523": (
                "The download server could not "
                "be reached (HTTP 523)."
            ),

            "HTTP_524": (
                "The upstream server took too "
                "long to respond (HTTP 524)."
            ),

            "SIZE_MISMATCH": (
                "The downloaded file size does "
                "not match the original file. "
                "The incorrect file was not uploaded."
            ),

            "INCOMPLETE_FILE": (
                "The server stopped sending data "
                "before the download completed."
            ),

            "EMPTY_FILE": (
                "The download server returned "
                "an empty file."
            ),

            "HTML_RESPONSE": (
                "The server returned a web page "
                "instead of a downloadable file."
            ),

            "INVALID_VIDEO": (
                "The downloaded file did not pass "
                "video validation."
            ),

            "NO_DISK_SPACE": (
                "The bot server does not have "
                "enough free disk space."
            ),

            "TIMEOUT": (
                "The download server took too "
                "long to respond."
            ),

            "REFRESH_TIMEOUT": (
                "DiskWala link refresh timed out."
            ),

            "REFRESH_FAILED": (
                "DiskWala did not provide valid "
                "refreshed file information."
            ),

            "MISSING_SHARE": (
                "The original DiskWala share link "
                "is missing. Please send it again."
            ),

            "LINK_REJECTED": (
                "DiskWala rejected the temporary "
                "download link."
            ),

            "DOWNLOAD_FAILED": (
                "The file download could not "
                "be completed."
            ),
        }

        if code in messages:
            return messages[code]

        if code.startswith("HTTP_"):
            return (
                "The file server returned HTTP "
                + code.split("_", 1)[1]
                + "."
            )

        return "The download could not be completed."


    def v10_setting(
        name,
        default,
        minimum,
        maximum,
    ):
        try:
            value = int(
                os.getenv(
                    name,
                    str(default),
                )
            )

        except (ValueError, TypeError):
            value = default

        return max(
            minimum,
            min(maximum, value),
        )


    async def improved_fetch(
        item,
        dest,
        connections=8,
        progress=None,
    ):
        """
        DiskWala Recovery V10.

        Uses existing protected download methods,
        verification and URL refresh functions.
        """

        if not isinstance(item, dict):
            raise download.DownloadError(
                "Invalid download information."
            )

        if not item.get("url"):
            raise download.DownloadError(
                "The resolver did not return "
                "a download URL."
            )

        current = dict(item)

        # Preserve normal non-DiskWala downloads.

        if not is_diskwala(current):
            return await fetch_with_profiles(
                current,
                dest,
                connections,
                progress,
                direct=False,
            )

        refresh_limit = v10_setting(
            "DW_RECOVERY_ATTEMPTS",
            1,
            1,
            2,
        )

        refresh_timeout = v10_setting(
            "DW_RECOVERY_TIMEOUT",
            25,
            10,
            60,
        )

        maximum_connections = v10_setting(
            "DW_DOWNLOAD_CONNECTIONS",
            16,
            1,
            16,
        )

        try:
            connections = max(
                1,
                min(
                    int(connections),
                    maximum_connections,
                ),
            )

        except (ValueError, TypeError):
            connections = min(
                8,
                maximum_connections,
            )

        history = []

        original_size = safe_size(
            current.get("size")
        )

        original_name = current.get("name")

        started = time.monotonic()

        log.info("=" * 60)

        log.info(
            "V10 DOWNLOAD START | "
            "host=%s expected=%d connections=%d",
            safe_host(current.get("url")),
            original_size,
            connections,
        )

        log.info("=" * 60)

        def fail(code):
            toolkits.remove_file(dest)

            log.error(
                "V10 DOWNLOAD FAILED | "
                "code=%s history=%s seconds=%.2f",
                code,
                ",".join(history),
                time.monotonic() - started,
            )

            raise download.DownloadError(
                v10_error_message(code)
                + "\n\nError code: "
                + code
            )


        async def attempt(
            candidate,
            stage,
            direct=False,
        ):
            """
            Execute one verified download attempt.
            """

            if not isinstance(candidate, dict):
                history.append(
                    "REFRESH_FAILED"
                )
                return None

            url = candidate.get("url")

            if not url:
                history.append(
                    "REFRESH_FAILED"
                )
                return None

            # Preserve existing URL safety checks.

            download._check_url(url)

            toolkits.remove_file(dest)

            attempt_started = time.monotonic()

            count = (
                1 if direct else connections
            )

            log.info(
                "V10 ATTEMPT | "
                "stage=%s host=%s "
                "connections=%d direct=%s "
                "expected=%d",
                stage,
                safe_host(url),
                count,
                direct,
                safe_size(candidate.get("size")),
            )

            try:
                written = await fetch_with_profiles(
                    candidate,
                    dest,
                    count,
                    progress,
                    direct=direct,
                )

                if not os.path.isfile(dest):
                    raise download.DownloadError(
                        "The downloaded file "
                        "does not exist."
                    )

                actual = os.path.getsize(dest)

                if actual <= 0:
                    raise download.DownloadError(
                        "The downloaded file is empty."
                    )

                if actual != written:
                    raise download.DownloadError(
                        "Downloaded byte count "
                        "verification failed."
                    )

                if (
                    original_size
                    and original_size != actual
                ):
                    log.warning(
                        "V10 SIZE CONFLICT | "
                        "expected=%d actual=%d",
                        original_size,
                        actual,
                    )

                    raise download.DownloadError(
                        "The downloaded file size "
                        "does not match the original."
                    )

                elapsed = max(
                    0.001,
                    time.monotonic()
                    - attempt_started,
                )

                speed = (
                    actual
                    / 1024
                    / 1024
                    / elapsed
                )

                item.update(candidate)

                log.info(
                    "V10 DOWNLOAD SUCCESS | "
                    "stage=%s bytes=%d "
                    "seconds=%.2f "
                    "speed=%.2f MiB/s",
                    stage,
                    actual,
                    elapsed,
                    speed,
                )

                return actual

            except asyncio.CancelledError:
                toolkits.remove_file(dest)

                log.info(
                    "V10 DOWNLOAD CANCELLED"
                )

                raise

            except (
                FileNotFoundHTTP,
                download.LinkExpired,
                download._BadRequest,
                download.DownloadError,
                asyncio.TimeoutError,
            ) as exc:
                toolkits.remove_file(dest)

                code = v10_error_code(exc)

                history.append(code)

                log.warning(
                    "V10 ATTEMPT FAILED | "
                    "stage=%s code=%s "
                    "exception=%s seconds=%.2f",
                    stage,
                    code,
                    type(exc).__name__,
                    time.monotonic()
                    - attempt_started,
                )

                # Do not repeatedly retry permission,
                # rate-limit or local disk errors.

                if code in {
                    "HTTP_401",
                    "HTTP_403",
                    "HTTP_410",
                    "HTTP_429",
                    "NO_DISK_SPACE",
                    "INVALID_VIDEO",
                }:
                    fail(code)

                # Preserve unexpected downloader errors
                # rather than hiding them.

                if code == "DOWNLOAD_FAILED":
                    raise

                return None


        # ====================================================
        # STAGE 1 - Normal optimized download
        # ====================================================

        result = await attempt(
            current,
            stage="initial",
            direct=False,
        )

        if result is not None:
            return result


        # ====================================================
        # STAGE 2 - Single-connection fallback
        # ====================================================

        last_code = (
            history[-1]
            if history
            else "DOWNLOAD_FAILED"
        )

        # Do not repeat a request with known incorrect
        # size information without refreshing metadata.

        if last_code not in {
            "SIZE_MISMATCH",
            "HTTP_404",
            "HTTP_400",
            "HTML_RESPONSE",
        }:
            log.info(
                "V10 SINGLE CONNECTION FALLBACK"
            )

            result = await attempt(
                current,
                stage="single",
                direct=True,
            )

            if result is not None:
                return result


        # ====================================================
        # STAGE 3 - Fresh share URL resolution
        # ====================================================

        reference = current.get("ref") or {}

        if (
            not isinstance(reference, dict)
            or not reference.get("share")
        ):
            fail("MISSING_SHARE")

        same_request_retried = False

        for attempt_number in range(
            1,
            refresh_limit + 1,
        ):
            await asyncio.sleep(
                min(attempt_number, 2)
            )

            log.info(
                "V10 REFRESH START | "
                "attempt=%d/%d",
                attempt_number,
                refresh_limit,
            )

            previous_fingerprint = (
                request_fingerprint(current)
            )

            try:
                async with asyncio.timeout(
                    refresh_timeout
                ):
                    fresh = (
                        await refresh_diskwala_item(
                            current,
                            resolver,
                            download,
                        )
                    )

            except asyncio.CancelledError:
                toolkits.remove_file(dest)
                raise

            except TimeoutError:
                history.append(
                    "REFRESH_TIMEOUT"
                )

                log.warning(
                    "V10 REFRESH TIMEOUT | "
                    "attempt=%d",
                    attempt_number,
                )

                continue

            except Exception as exc:
                history.append(
                    "REFRESH_FAILED"
                )

                log.warning(
                    "V10 REFRESH ERROR | "
                    "attempt=%d type=%s",
                    attempt_number,
                    type(exc).__name__,
                )

                continue

            if not isinstance(fresh, dict):
                history.append(
                    "REFRESH_FAILED"
                )

                log.warning(
                    "V10 REFRESH EMPTY | "
                    "attempt=%d",
                    attempt_number,
                )

                continue

            fresh_url = fresh.get("url")

            if not fresh_url:
                history.append(
                    "REFRESH_FAILED"
                )

                continue

            if not valid_download_url(
                fresh_url,
                resolver,
            ):
                history.append(
                    "REFRESH_FAILED"
                )

                continue

            download._check_url(
                fresh_url
            )

            fresh_size = safe_size(
                fresh.get("size")
            )

            if (
                original_size
                and fresh_size
                and original_size != fresh_size
            ):
                history.append(
                    "SIZE_MISMATCH"
                )

                log.warning(
                    "V10 REFRESH SIZE CONFLICT | "
                    "original=%d refreshed=%d",
                    original_size,
                    fresh_size,
                )

                continue

            if original_size:
                fresh["size"] = original_size

            if original_name:
                fresh["name"] = original_name

            fresh_fingerprint = (
                request_fingerprint(fresh)
            )

            same_request = (
                previous_fingerprint
                == fresh_fingerprint
            )

            if same_request:
                if same_request_retried:
                    log.warning(
                        "V10 DUPLICATE REQUEST STOP"
                    )

                    break

                same_request_retried = True

                log.info(
                    "V10 REFRESH SAME REQUEST | "
                    "allowing one bounded retry"
                )

            else:
                log.info(
                    "V10 REFRESH NEW REQUEST"
                )

            current = fresh

            result = await attempt(
                current,
                stage=(
                    f"refresh_{attempt_number}"
                ),
                direct=True,
            )

            if result is not None:
                log.info(
                    "V10 RECOVERY SUCCESS | "
                    "attempt=%d bytes=%d",
                    attempt_number,
                    result,
                )

                return result


        # ====================================================
        # STAGE 4 - Report actual download failure
        # ====================================================

        toolkits.remove_file(dest)

        if not history:
            fail("DOWNLOAD_FAILED")

        substantive_errors = [
            code
            for code in history
            if code not in {
                "REFRESH_FAILED",
                "REFRESH_TIMEOUT",
            }
        ]

        if substantive_errors:
            final_code = substantive_errors[-1]
        else:
            final_code = history[-1]

        fail(final_code)


    # ========================================================
    # Activate Recovery V10
    # ========================================================

    download.fetch = improved_fetch

    log.info("=" * 60)

    log.info(
        "DISKWALA RECOVERY V10 ACTIVE"
    )

    log.info(
        "Verified downloads enabled"
    )

    log.info(
        "Fresh URL recovery enabled"
    )

    log.info(
        "Specific HTTP error reporting enabled"
    )

    log.info(
        "Bounded duplicate URL retry enabled"
    )

    log.info("=" * 60)


    download._http_recovery_v6 = True

    log.info("=" * 60)

    log.info(
        "DiskwalaV1 HTTP Recovery V%s initialized",
        VERSION,
    )

    log.info(
        "Single-file startup enabled."
    )

    log.info(
        "HTTP 400 and 404 recovery enabled."
    )

    log.info(
        "HTTP 431 reduced-header recovery enabled."
    )

    log.info(
        "HTTP 520-524 retry support enabled."
    )

    log.info(
        "Domain-specific cookie filtering enabled."
    )

    log.info(
        "Download URL prioritization enabled."
    )

    log.info(
        "Single-connection recovery enabled."
    )

    log.info(
        "Maximum URL refresh attempts: %d",
        MAX_REFRESH_ATTEMPTS,
    )

    log.info(
        "Failed URL tracking enabled."
    )

    log.info(
        "Video validation enabled."
    )

    log.info("=" * 60)


# ============================================================
# Startup verification
# ============================================================

def verify_project_modules(
    download,
    resolver,
    toolkits,
):
    """
    Detect incompatible project modules before accepting jobs.
    """

    required = {
        "handlers.download": (
            download,
            (
                "fetch",
                "_check_status",
                "_check_url",
                "_clean_headers",
                "_session",
                "_single",
                "_State",
                "_Blocked",
                "_Retry",
                "_NoRange",
                "_BadRequest",
                "_expired_or_limited",
                "_net_error",
                "DownloadError",
                "LinkExpired",
                "RETRY_STATUSES",
                "aiohttp",
            ),
        ),
        "handlers.resolver": (
            resolver,
            (
                "_build_item",
                "_find_url",
                "_walk",
                "_is_temp_info_url",
                "refresh_url",
            ),
        ),
        "handlers.toolkits": (
            toolkits,
            (
                "remove_file",
                "disk_fits",
                "start_web",
                "stop_web",
                "clean_temp_dir",
            ),
        ),
    }

    missing = []

    for module_name, details in required.items():
        module, attributes = details

        for attribute in attributes:
            if not hasattr(module, attribute):
                missing.append(
                    f"{module_name}.{attribute}"
                )

    if missing:
        raise RuntimeError(
            "Missing required project functions: "
            + ", ".join(missing)
        )

    log.info(
        "Project module compatibility checks passed."
    )


# ============================================================
# Graceful shutdown
# ============================================================

async def shutdown(
    started,
    core_client,
    dbmain,
    toolkits,
    uploader,
):
    async def step(label, operation):
        try:
            await operation()

        except Exception as exc:
            log.warning(
                "Shutdown step failed | "
                "step=%s error=%s",
                label,
                type(exc).__name__,
            )

    await step(
        "download jobs",
        uploader.cancel_all,
    )

    await step(
        "user client",
        core_client.stop_user,
    )

    if started["bot"]:
        await step(
            "telegram bot",
            core_client.bot.stop,
        )

    if started["db"]:
        try:
            dbmain.close()

        except Exception as exc:
            log.warning(
                "MongoDB shutdown error=%s",
                type(exc).__name__,
            )

    if started["web"]:
        await step(
            "health-check server",
            toolkits.stop_web,
        )

    try:
        toolkits.clean_temp_dir()

    except Exception as exc:
        log.warning(
            "Temporary cleanup error=%s",
            type(exc).__name__,
        )

    log.info(
        "DiskwalaV1 shutdown completed."
    )


# ============================================================
# Main startup
# ============================================================

async def main():
    from core import config

    logging.basicConfig(
        level=getattr(
            logging,
            str(config.LOG_LEVEL).upper(),
            logging.INFO,
        ),
        format=(
            "%(asctime)s | %(levelname)s | "
            "%(name)s | %(message)s"
        ),
    )

    logging.getLogger(
        "pyrogram"
    ).setLevel(logging.WARNING)

    logging.getLogger(
        "asyncio"
    ).setLevel(logging.WARNING)

    log.info("=" * 60)

    log.info(
        "Starting DiskwalaV1 V%s",
        VERSION,
    )

    log.info(
        "Python version: %s",
        sys.version.split()[0],
    )

    log.info("=" * 60)

    # --------------------------------------------------------
    # Existing project modules
    # --------------------------------------------------------

    from core import client as core_client
    from core import dbmain

    from handlers import (
        callback,
        toolkits,
        uploader,
        download,
        resolver,
        diskwala,
    )

    # --------------------------------------------------------
    # Verify project compatibility
    # --------------------------------------------------------
    # handlers/resolver.py is now only a router. The Diskwala code
    # these checks and patches work on lives in handlers/diskwala.py.

    verify_project_modules(
        download,
        diskwala,
        toolkits,
    )

    # --------------------------------------------------------
    # Install recovery
    # --------------------------------------------------------

    install_http_recovery(
        download,
        diskwala,
        toolkits,
    )

    # --------------------------------------------------------
    # Shutdown signal handlers
    # --------------------------------------------------------

    stop = asyncio.Event()

    running_loop = asyncio.get_running_loop()

    def request_stop(*_):
        if not stop.is_set():
            log.info(
                "Shutdown signal received."
            )

            stop.set()

    for sig in (
        signal.SIGINT,
        signal.SIGTERM,
    ):
        try:
            running_loop.add_signal_handler(
                sig,
                request_stop,
            )

        except (
            NotImplementedError,
            RuntimeError,
        ):
            signal.signal(
                sig,
                lambda *_: running_loop.call_soon_threadsafe(
                    request_stop
                ),
            )

    started = {
        "web": False,
        "db": False,
        "bot": False,
    }

    try:
        # ----------------------------------------------------
        # Render health-check server
        # ----------------------------------------------------

        log.info(
            "Starting health-check server on port %s",
            config.PORT,
        )

        await toolkits.start_web(
            config.PORT
        )

        started["web"] = True

        log.info(
            "Health-check server started."
        )

        # ----------------------------------------------------
        # Temporary directory cleanup
        # ----------------------------------------------------

        toolkits.clean_temp_dir()

        log.info(
            "Temporary directory cleanup completed."
        )

        # ----------------------------------------------------
        # Check media utilities
        # ----------------------------------------------------

        if shutil.which("ffmpeg"):
            log.info(
                "FFmpeg available."
            )

        else:
            log.warning(
                "FFmpeg is missing."
            )

        if shutil.which("ffprobe"):
            log.info(
                "FFprobe available."
            )

        else:
            log.warning(
                "FFprobe is missing."
            )

        # ----------------------------------------------------
        # MongoDB connection
        # ----------------------------------------------------

        log.info(
            "Connecting to MongoDB..."
        )

        await dbmain.connect()

        started["db"] = True

        log.info(
            "MongoDB connected."
        )

        # ----------------------------------------------------
        # Telegram handler registration
        # ----------------------------------------------------

        callback.register(
            core_client.bot
        )

        uploader.register(
            core_client.bot
        )

        log.info(
            "Telegram handlers registered."
        )

        # ----------------------------------------------------
        # Telegram bot startup
        # ----------------------------------------------------

        log.info(
            "Starting Telegram bot..."
        )

        await core_client.bot.start()

        started["bot"] = True

        me = await core_client.bot.get_me()

        log.info(
            "Telegram bot started as @%s",
            me.username,
        )

        # ----------------------------------------------------
        # Optional Premium user account
        # ----------------------------------------------------

        try:
            user_started = await core_client.start_user()

            if user_started:
                log.info(
                    "User client started | Premium=%s",
                    core_client.state.get("premium"),
                )

            else:
                log.info(
                    "Running without optional user client."
                )

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            log.warning(
                "Optional user client did not start | "
                "error=%s",
                type(exc).__name__,
            )

        # ----------------------------------------------------
        # Ready
        # ----------------------------------------------------

        log.info("=" * 60)

        log.info(
            "DISKWALAV1 V%s STARTED",
            VERSION,
        )

        log.info(
            "DiskwalaV1 is ready to receive links."
        )

        log.info("=" * 60)

        await stop.wait()

        log.info(
            "Stopping DiskwalaV1..."
        )

    finally:
        await shutdown(
            started,
            core_client,
            dbmain,
            toolkits,
            uploader,
        )


# ============================================================
# Entry point
# ============================================================

if __name__ == "__main__":
    exit_code = 0

    try:
        loop.run_until_complete(
            main()
        )

    except KeyboardInterrupt:
        log.info(
            "Bot interrupted by user."
        )

    except SystemExit:
        raise

    except Exception:
        logging.getLogger(
            "diskwala"
        ).exception(
            "DiskwalaV1 stopped because of an error."
        )

        exit_code = 1

    finally:
        if not loop.is_closed():

            pending = [
                task
                for task in asyncio.all_tasks(loop)
                if not task.done()
            ]

            for task in pending:
                task.cancel()

            if pending:
                loop.run_until_complete(
                    asyncio.gather(
                        *pending,
                        return_exceptions=True,
                    )
                )

            loop.run_until_complete(
                loop.shutdown_asyncgens()
            )

            loop.run_until_complete(
                loop.shutdown_default_executor()
            )

            loop.close()

    sys.exit(exit_code)
