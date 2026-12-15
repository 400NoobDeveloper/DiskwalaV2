"""
DiskwalaV1 - Resolver V13
Render-compatible metadata resolution.
Python 3.11+
"""

import asyncio
import json
import logging
import mimetypes
import os
import re

from urllib.parse import (
    unquote,
    urljoin,
    urlsplit,
)

from handlers import toolkits


log = logging.getLogger("diskwala-resolver")

VERSION = "13.0"


# ============================================================
# Configuration
# ============================================================

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DISKWALA_DOMAINS = (
    "diskwala.com",
    "diskwala.net",
    "filecrush.com",
    "filecrush.net",
    "filesadda.com",
    "filesadda.net",
)

TEMP_INFO_MARKERS = (
    "temp_info",
    "temp-info",
    "file/temp",
    "fileinfo",
    "file_info",
    "file-info",
)

DIRECT_URL_KEYS = (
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
    "file_url",
    "fileUrl",
    "fileURL",
    "file_link",
    "fileLink",
    "url",
    "media_url",
    "mediaUrl",
    "stream_url",
    "streamUrl",
)

EXPLICIT_URL_KEYS = DIRECT_URL_KEYS[:16]

NAME_KEYS = (
    "name",
    "fileName",
    "file_name",
    "filename",
    "originalName",
    "original_name",
    "title",
)

SIZE_KEYS = (
    "sizeBytes",
    "size_bytes",
    "fileSizeBytes",
    "file_size_bytes",
    "sizebytes",
    "fileSize",
    "file_size",
    "size",
)

FILE_CONTAINER_KEYS = (
    "fileInfo",
    "file_info",
    "file",
    "fileDetails",
    "file_details",
    "fileData",
    "file_data",
)

VIDEO_EXTENSIONS = (
    ".mp4",
    ".mkv",
    ".webm",
    ".avi",
    ".mov",
    ".flv",
    ".wmv",
    ".m4v",
    ".3gp",
    ".mpeg",
    ".mpg",
)

AUDIO_EXTENSIONS = (
    ".mp3",
    ".m4a",
    ".aac",
    ".wav",
    ".flac",
    ".ogg",
    ".opus",
)

IMAGE_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
)

REJECTED_EXTENSIONS = (
    ".html",
    ".htm",
    ".css",
    ".js",
    ".json",
    ".xml",
    ".woff",
    ".woff2",
    ".ttf",
    ".ico",
    ".svg",
    ".m3u8",
    ".mpd",
    ".m4s",
    ".ts",
)

REJECTED_PATHS = (
    "/thumbnail/",
    "/thumbnails/",
    "/thumb/",
    "/avatar/",
    "/avatars/",
    "/favicon/",
    "/advertisement/",
    "/analytics/",
    "/tracking/",
    "/banner/",
)

MAX_METADATA_BYTES = 4 * 1024 * 1024


def _env_int(name, default, minimum, maximum):
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default

    return max(minimum, min(maximum, value))


# ============================================================
# Exceptions
# ============================================================

class ResolveError(Exception):
    """Safe error message for Telegram users."""


# ============================================================
# URL validation
# ============================================================

def _safe_host(url):
    try:
        return urlsplit(str(url)).hostname or "unknown"
    except (ValueError, TypeError):
        return "unknown"


def _host_matches(hostname):
    hostname = str(hostname or "").lower().rstrip(".")

    return any(
        hostname == domain
        or hostname.endswith("." + domain)
        for domain in DISKWALA_DOMAINS
    )


def _is_http_url(value):
    if not isinstance(value, str):
        return False

    value = value.strip()

    if not value:
        return False

    if "\\" in value:
        return False

    if any(
        ord(char) < 32 or ord(char) == 127
        for char in value
    ):
        return False

    try:
        parsed = urlsplit(value)

        if parsed.scheme not in ("http", "https"):
            return False

        if not parsed.hostname:
            return False

        if parsed.username is not None:
            return False

        if parsed.password is not None:
            return False

        if parsed.port is not None:
            if not 1 <= parsed.port <= 65535:
                return False

        return True

    except (ValueError, TypeError):
        return False


def _is_temp_info_url(url):
    try:
        path = unquote(urlsplit(str(url)).path).lower()

        return any(
            marker in path
            for marker in TEMP_INFO_MARKERS
        )

    except (ValueError, TypeError):
        return False


def _valid_file_url(url, share_url=None):
    if not _is_http_url(url):
        return False

    try:
        url = url.strip()
        parsed = urlsplit(url)
        path = unquote(parsed.path).lower()

        if not path or path == "/":
            return False

        if parsed.port not in (None, 80, 443):
            return False

        if _is_temp_info_url(url):
            return False

        if path.endswith(REJECTED_EXTENSIONS):
            return False

        if any(
            marker in path
            for marker in REJECTED_PATHS
        ):
            return False

        if share_url:
            original = urlsplit(share_url)

            if (
                parsed.hostname == original.hostname
                and parsed.path.rstrip("/")
                == original.path.rstrip("/")
                and parsed.query == original.query
            ):
                return False

        if _host_matches(parsed.hostname):
            if re.match(
                r"^/(app|share|sharing|view|s)/",
                path,
            ):
                return False

        from handlers import download

        try:
            download._check_url(url)
        except download.DownloadError:
            return False

        return True

    except (ValueError, TypeError):
        return False


def _is_direct_media_url(url, content_type=""):
    if not _valid_file_url(url):
        return False

    mime = str(content_type or "").split(";")[0].lower()

    if mime.startswith(("video/", "audio/")):
        return True

    if mime == "application/octet-stream":
        return True

    return urlsplit(url).path.lower().endswith(
        VIDEO_EXTENSIONS + AUDIO_EXTENSIONS
    )


def _extract_id_from_url(share_url):
    try:
        parts = [
            unquote(part)
            for part in urlsplit(share_url).path.split("/")
            if part
        ]

        return parts[-1] if parts else None

    except (ValueError, TypeError):
        return None


# ============================================================
# Metadata parsing
# ============================================================

def _walk(value, depth=0):
    if depth > 20:
        return

    if isinstance(value, dict):
        yield value

        for child in value.values():
            yield from _walk(child, depth + 1)

    elif isinstance(value, list):
        for child in value:
            yield from _walk(child, depth + 1)


def _decode_json(value):
    for _ in range(3):
        if not isinstance(value, str):
            break

        value = value.strip()

        if not value:
            break

        if len(value) > MAX_METADATA_BYTES:
            break

        if value[0] not in ('{', '[', '"'):
            break

        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            break

    return value


def _normalize_payload(value, depth=0):
    if depth > 12:
        return None

    if isinstance(value, dict):
        result = {}

        for key, child in value.items():
            if key in (
                "data",
                "result",
                "payload",
                "response",
                *FILE_CONTAINER_KEYS,
            ):
                child = _decode_json(child)

            result[key] = _normalize_payload(
                child,
                depth + 1,
            )

        return result

    if isinstance(value, list):
        return [
            _normalize_payload(child, depth + 1)
            for child in value
        ]

    return value


def _find_value(payload, keys):
    if not isinstance(payload, dict):
        return None

    for key in keys:
        value = payload.get(key)

        if isinstance(value, str) and value.strip():
            return value.strip()

    return None


def _file_nodes(payload):
    seen = set()

    for node in _walk(payload):
        for key in FILE_CONTAINER_KEYS:
            child = node.get(key)

            if not isinstance(child, dict):
                continue

            if id(child) in seen:
                continue

            seen.add(id(child))
            yield child

        if id(node) in seen:
            continue

        has_name = bool(
            _find_value(node, NAME_KEYS)
        )

        has_metadata = any(
            key in node
            for key in (
                *SIZE_KEYS,
                "mimeType",
                "mime_type",
                "mime",
                "extension",
                "ext",
            )
        )

        has_explicit_url = any(
            isinstance(node.get(key), str)
            and bool(node[key].strip())
            for key in EXPLICIT_URL_KEYS
        )

        if (
            has_name
            and (has_metadata or has_explicit_url)
        ):
            seen.add(id(node))
            yield node


def _normalize_url(value, base_url=None):
    if not isinstance(value, str):
        return None

    value = value.strip()

    if not value:
        return None

    if value.startswith("//"):
        value = "https:" + value

    elif (
        base_url
        and value.startswith("/")
        and not value.startswith("//")
    ):
        value = urljoin(base_url, value)

    return value


def _file_candidates(
    payload,
    share_url=None,
    base_url=None,
):
    """
    V13.1 file candidate extraction.

    Supports additional explicit download URL fields
    and nested file download dictionaries.

    All candidate URLs must pass existing validation.
    """

    seen = set()

    additional_keys = (
        "downloadUri",
        "download_uri",
        "downloadHref",
        "download_href",
        "downloadURL",
        "directDownloadURL",
        "directDownloadLink",
        "direct_download_link",
        "fileDownloadUrl",
        "fileDownloadURL",
        "file_download_url",
        "fileDownloadLink",
        "file_download_link",
        "fileURL",
        "fileUri",
        "file_uri",
        "signedUrl",
        "signedURL",
        "signed_url",
        "presignedUrl",
        "presignedURL",
        "presigned_url",
    )

    supported_keys = tuple(
        dict.fromkeys(
            DIRECT_URL_KEYS + additional_keys
        )
    )

    nested_keys = (
        "download",
        "downloadInfo",
        "download_info",
        "downloadDetails",
        "download_details",
        "fileDownload",
        "file_download",
        "downloadData",
        "download_data",
    )

    for info in _file_nodes(payload):

        if not isinstance(info, dict):
            continue

        if (
            info.get("success") is False
            or info.get("status") is False
        ):
            continue

        sources = [
            (info, "file"),
        ]

        for nested_key in nested_keys:
            nested = info.get(nested_key)

            if isinstance(nested, str):
                nested = _decode_json(nested)

            if not isinstance(nested, dict):
                continue

            if (
                nested.get("success") is False
                or nested.get("status") is False
            ):
                continue

            sources.append(
                (nested, nested_key)
            )

        for source, source_name in sources:

            for priority, key in enumerate(
                supported_keys
            ):
                raw_value = source.get(key)

                if not isinstance(raw_value, str):
                    continue

                value = _normalize_url(
                    raw_value,
                    base_url or share_url,
                )

                if not value:
                    continue

                if value in seen:
                    continue

                if not _valid_file_url(
                    value,
                    share_url,
                ):
                    continue

                seen.add(value)

                normalized_info = dict(info)
                normalized_info[key] = value

                log.info(
                    "V13.1 VALID FILE FIELD | "
                    "container=%s field=%s",
                    source_name,
                    key,
                )

                yield {
                    "url": value,
                    "info": normalized_info,
                    "field": key,
                    "priority": priority,
                }


def _find_url(payload):
    for candidate in _file_candidates(payload):
        return candidate["url"]

    return None


# ============================================================
# File size
# ============================================================

def _positive_size(value):
    if isinstance(value, bool):
        return 0

    if isinstance(value, int):
        return value if value > 0 else 0

    if isinstance(value, float):
        if value > 0 and value.is_integer():
            return int(value)

    if isinstance(value, str):
        value = value.strip()

        if (
            value.isdigit()
            and len(value) <= 20
        ):
            return int(value)

    return 0


def _find_size(payload, direct_url=None):
    if not isinstance(payload, (dict, list)):
        return 0

    nodes = list(_file_nodes(payload))

    if isinstance(payload, dict):
        nodes.append(payload)

    if direct_url:
        matching = [
            node
            for node in nodes
            if any(
                node.get(key) == direct_url
                for key in DIRECT_URL_KEYS
            )
        ]

        if matching:
            nodes = matching

    for node in nodes:
        for key in SIZE_KEYS:
            size = _positive_size(node.get(key))

            if size:
                return size

    return 0


# ============================================================
# Filename and media detection
# ============================================================

def _safe_filename(name):
    name = str(name or "diskwala_file")

    name = re.sub(
        r'[\x00-\x1f\x7f<>:"/\\|?*]',
        "_",
        name,
    )

    name = name.strip(" .")

    if not name or name in (".", ".."):
        return "diskwala_file"

    stem, extension = os.path.splitext(name)

    if len(extension) > 20:
        extension = ""

    return (
        stem[:200] + extension
    ) or "diskwala_file"


def _make_filename(info):
    name = _find_value(info, NAME_KEYS)

    if not name:
        name = "diskwala_file"

    extension = _find_value(
        info,
        ("extension", "ext"),
    )

    if extension:
        extension = extension.lstrip(".").lower()

        if (
            re.fullmatch(r"[a-z0-9]{1,12}", extension)
            and not os.path.splitext(name)[1]
        ):
            name += "." + extension

    return _safe_filename(name)


def _detect_media_type(filename, content_type=""):
    filename = filename.lower()
    mime = str(content_type or "").lower()

    if mime.startswith("video/"):
        return "video"

    if mime.startswith("audio/"):
        return "audio"

    if mime.startswith("image/"):
        return "photo"

    if filename.endswith(VIDEO_EXTENSIONS):
        return "video"

    if filename.endswith(AUDIO_EXTENSIONS):
        return "audio"

    if filename.endswith(IMAGE_EXTENSIONS):
        return "photo"

    return "document"


def _get_content_type(info, filename):
    for key in (
        "mimeType",
        "mime_type",
        "mime",
        "contentType",
        "type",
    ):
        value = info.get(key)

        if not isinstance(value, str):
            continue

        value = value.split(";")[0].strip().lower()

        if "/" not in value:
            continue

        if value in (
            "application/json",
            "text/html",
            "application/xhtml+xml",
        ):
            continue

        return value

    guessed, _ = mimetypes.guess_type(filename)

    return guessed or "application/octet-stream"


# ============================================================
# Build downloader item
# ============================================================

def _build_item(
    share_url,
    payload,
    direct_url,
    response_headers=None,
    cookies=None,
):
    if not _valid_file_url(direct_url, share_url):
        raise ResolveError(
            "DiskWala returned an invalid file URL. [R13-10]"
        )

    if not isinstance(payload, dict):
        payload = {}

    info = payload.get("fileInfo")

    if not isinstance(info, dict):
        info = payload

    filename = _make_filename(info)

    if filename == "diskwala_file":
        basename = unquote(
            urlsplit(direct_url).path
        ).rsplit("/", 1)[-1]

        if basename and "." in basename:
            filename = _safe_filename(basename)

    size = _find_size(payload, direct_url)

    content_type = _get_content_type(
        info,
        filename,
    )

    response_headers = response_headers or {}

    response_mime = str(
        response_headers.get("content-type") or ""
    ).split(";")[0].strip().lower()

    if response_mime.startswith(
        ("video/", "audio/", "image/")
    ):
        content_type = response_mime

    parsed = urlsplit(share_url)

    headers = {
        "User-Agent": USER_AGENT,
        "Referer": share_url,
        "Origin": f"{parsed.scheme}://{parsed.netloc}",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }

    cookie_parts = []

    for cookie in cookies or []:
        if not isinstance(cookie, dict):
            continue

        name = cookie.get("name")
        value = cookie.get("value")

        if not name or not value:
            continue

        if any(
            character in str(name) + str(value)
            for character in ("\r", "\n", ";")
        ):
            continue

        cookie_parts.append(f"{name}={value}")

    if cookie_parts:
        headers["Cookie"] = "; ".join(cookie_parts)

    try:
        media = toolkits.media_type(
            filename,
            content_type,
        )
    except Exception:
        media = None

    if not media:
        media = _detect_media_type(
            filename,
            content_type,
        )

    log.info(
        "V13 ITEM READY | size=%d media=%s",
        size,
        media,
    )

    return {
        "name": filename,
        "size": size,
        "url": direct_url,
        "headers": headers,
        "source": "diskwala",
        "folder": "",
        "ref": {
            "share": share_url,
        },
        "content_type": content_type,
        "media": media,
    }


# ============================================================
# Browser resolver
# ============================================================

# DISKWALA_BROWSER_RECOVERY_V17

import unicodedata


def _v17_normalize(value):
    """Normalize browser control labels."""

    if not isinstance(value, str):
        return ""

    value = unicodedata.normalize(
        "NFKC",
        value,
    )

    value = value.casefold()

    value = re.sub(
        r"[\u200b-\u200f\u2060\ufeff]",
        "",
        value,
    )

    value = re.sub(
        r"[_\-]+",
        " ",
        value,
    )

    value = re.sub(
        r"[^\w\s]",
        " ",
        value,
    )

    return " ".join(value.split())


def _v17_clean_label(value, filename=""):
    """Remove filename and file-size decorations."""

    if not isinstance(value, str):
        return ""

    value = unicodedata.normalize(
        "NFKC",
        value,
    ).casefold()

    if isinstance(filename, str) and filename.strip():

        filename = unicodedata.normalize(
            "NFKC",
            filename.strip(),
        ).casefold()

        if len(filename) >= 3:
            value = value.replace(
                filename,
                " ",
            )

    value = re.sub(
        r"(?<!\w)"
        r"\d+(?:[.,]\d+)?\s*"
        r"(?:bytes?|kb|mb|gb|tb|kib|mib|gib|tib)"
        r"(?!\w)",
        " ",
        value,
        flags=re.I,
    )

    return _v17_normalize(value)


_V17_ALLOWED_LABELS = frozenset({
    "download",
    "download now",
    "download file",
    "download file now",
    "download this file",
    "download your file",
    "download the file",
    "download original",
    "download original file",
    "download video",
    "download audio",
    "download image",
    "download document",
    "download button",
    "download btn",
    "direct download",
    "direct download file",
    "download directly",
    "free download",
    "free download now",
    "download for free",
    "download free",
    "download free now",
    "download file for free",
    "start download",
    "start download now",
    "start downloading",
    "start file download",
    "get download link",
    "get direct download link",
    "generate download link",
    "generate direct download link",
    "create download link",
    "continue to download",
    "continue download",
    "download to device",
    "download to computer",
    "download to your device",
    "download on browser",
    "download in browser",
    "download via browser",
    "download through browser",
    "download from browser",
    "download using browser",
    "browser download",
    "web download",
    "download via web",
    "download on web",
    "normal download",
    "standard download",
    "download original quality",
    "click to download",
    "click here to download",
    "click here to download file",
    "download this video",
    "download this image",
    "download this document",
    "download to local storage",
    "save and download",
    "file download",
    "download link",
    "download slowly",
    "slow download",
    "download anyway",
})


_V17_BLOCKED_GROUPS = {
    "application": (
        "download app",
        "download the app",
        "download our app",
        "download application",
        "download apk",
        "download manager",
        "open in app",
        "get the app",
        "install",
        "play store",
        "app store",
        "google play",
        "extension",
        "android app",
        "ios app",
        "desktop app",
    ),

    "subscription": (
        "premium",
        "subscribe",
        "subscription",
        "upgrade",
        "purchase",
        "payment",
        "buy now",
        "paid download",
        "checkout",
    ),

    "authentication": (
        "sign in",
        "sign up",
        "log in",
        "login",
        "register",
        "create account",
        "authenticate",
    ),

    "advertisement": (
        "advertisement",
        "sponsored",
        "watch ad",
        "watch ads",
        "claim reward",
    ),

    "unrelated": (
        "cancel",
        "delete",
        "remove",
        "report",
        "logout",
        "log out",
        "download history",
        "download settings",
        "download statistics",
    ),
}


def _v17_safe_label_summary(values):
    """
    Return only recognized diagnostic words.

    No URLs, filenames, IDs, query strings or arbitrary
    browser text are exposed in application logs.
    """

    vocabulary = {
        "download",
        "downloads",
        "downloading",
        "file",
        "free",
        "now",
        "direct",
        "original",
        "browser",
        "web",
        "video",
        "audio",
        "image",
        "document",
        "app",
        "application",
        "android",
        "ios",
        "apk",
        "install",
        "premium",
        "fast",
        "slow",
        "standard",
        "normal",
        "button",
        "link",
        "generate",
        "create",
        "start",
        "continue",
        "click",
        "here",
        "device",
        "computer",
        "login",
        "sign",
        "register",
        "open",
        "manager",
        "store",
        "play",
        "subscribe",
        "advertisement",
        "with",
        "without",
        "using",
        "via",
        "in",
        "on",
        "to",
        "for",
        "your",
        "this",
        "the",
        "get",
        "save",
    }

    result = []

    for value in values:

        text = _v17_normalize(value)

        tokens = []

        for token in text.split()[:16]:

            if token in vocabulary:
                tokens.append(token)

            elif token.isdigit():
                tokens.append("<number>")

            else:
                tokens.append("<other>")

        if tokens:
            summarized = " ".join(tokens)

            if summarized not in result:
                result.append(summarized)

    return " | ".join(result[:4])[:240] or "unknown"


# DISKWALA_BROWSER_RECOVERY_V18

_V18_EXTRA_LABELS = frozenset({
    "download this file",
    "download the file",
    "download your file",
    "download original file",
    "download original file now",
    "download file here",
    "download file directly",
    "download file for free",
    "download this file now",
    "download the file now",
    "download your file now",
    "click to download file",
    "click to download the file",
    "click to download this file",
    "click to download your file",
    "click here to download file",
    "click here to download the file",
    "click here to download this file",
    "click here to download your file",
    "tap to download",
    "tap to download file",
    "tap to download this file",
    "tap here to download",
    "tap here to download file",
    "press to download",
    "press to download file",
    "start file download",
    "start downloading file",
    "start downloading this file",
    "start downloading the file",
    "continue to download file",
    "continue to download this file",
    "continue to download the file",
    "download with browser",
    "download with your browser",
    "download using web browser",
    "download using your browser",
    "download using the browser",
    "download through your browser",
    "download via web browser",
    "download in web browser",
    "download in your browser",
    "download from web browser",
    "download on this device",
    "download to this device",
    "download to my device",
    "download to your computer",
    "download to local device",
    "download to local storage",
    "download to device storage",
    "download directly to device",
    "save file",
    "save this file",
    "save the file",
    "save to device",
    "save to your device",
    "get file",
    "get this file",
    "get the file",
    "free file download",
    "direct file download",
    "download file via browser",
    "download file in browser",
    "download file using browser",
})


_V18_EXTRA_BLOCKED = (
    "download app",
    "download application",
    "download our app",
    "download the app",
    "download android app",
    "download ios app",
    "download apk",
    "download manager",
    "open app",
    "open in app",
    "install app",
    "install application",
    "play store",
    "google play",
    "app store",
    "get the app",
    "desktop client",
    "browser extension",
    "download software",
    "subscription",
    "premium",
    "upgrade",
    "purchase",
    "payment",
    "checkout",
    "sign in",
    "sign up",
    "login",
    "log in",
    "register",
    "authenticate",
    "advertisement",
    "sponsored",
    "watch ad",
    "watch ads",
    "claim reward",
    "delete file",
    "remove file",
    "report file",
    "download history",
    "download settings",
    "cancel download",
    "pause download",
    "stop download",
)


def _v17_classify_control(labels, filename=""):
    """
    V18.1 classifier with backwards-compatible V17 signature.

    Returns:
        accepted, reason, normalized_label
    """

    if not isinstance(labels, (list, tuple)):
        return False, "invalid_labels", ""

    raw_labels = []
    normalized = []

    for value in labels:

        if not isinstance(value, str):
            continue

        raw = _v17_normalize(value)

        if raw:
            raw_labels.append(raw)

        cleaned = _v17_clean_label(
            value,
            filename,
        )

        if cleaned and cleaned not in normalized:
            normalized.append(cleaned)

    if not normalized:
        return False, "empty", ""

    raw_combined = " ".join(raw_labels)

    combined = " ".join(normalized)

    if not re.search(
        r"\b(?:download|downloading|save|get)\b",
        combined,
    ):
        return False, "not_download", ""

    # Preserve existing V17 blocked categories.

    for category, phrases in _V17_BLOCKED_GROUPS.items():

        for phrase in phrases:

            pattern = (
                r"(?<!\w)"
                + re.escape(phrase)
                + r"(?!\w)"
            )

            if re.search(pattern, raw_combined):
                return False, category, ""

    # Additional application, subscription and
    # unrelated-control protection.

    for phrase in _V18_EXTRA_BLOCKED:

        pattern = (
            r"(?<!\w)"
            + re.escape(phrase)
            + r"(?!\w)"
        )

        if re.search(pattern, raw_combined):
            return False, "blocked_action", ""

    # Reject application-related controls even when
    # another attribute contains a valid download label.

    if re.search(
        r"\b(?:app|apk|application|installer)\b",
        raw_combined,
    ):
        return False, "application", ""

    # Reject instructions and unavailable actions.

    if re.search(
        r"\b(?:cannot|unavailable|expired|denied|restricted)\b"
        r"|\b(?:not available|not allowed|not supported)\b",
        raw_combined,
    ):
        return False, "unavailable", ""

    for text in normalized:

        if len(text) > 110:
            continue

        if text in _V17_ALLOWED_LABELS:
            return True, "v17_recognized", text

        if text in _V18_EXTRA_LABELS:
            return True, "v18_recognized", text

        if re.fullmatch(
            r"(?:free |direct |normal |standard )?"
            r"download"
            r"(?: this| your| the| original)?"
            r"(?: file| video| image| audio| document)?"
            r"(?: now| for free| directly)?",
            text,
        ):
            return True, "file_action", text

        if re.fullmatch(
            r"(?:click|tap|press)"
            r"(?: here)?"
            r" to download"
            r"(?: this| your| the)?"
            r"(?: file| video| image| audio| document)?"
            r"(?: now)?",
            text,
        ):
            return True, "interactive_action", text

        if re.fullmatch(
            r"download"
            r"(?: file)?"
            r" (?:in|via|using|through|on|with|from)"
            r" (?:your |the )?"
            r"(?:web )?browser"
            r"(?: now)?",
            text,
        ):
            return True, "browser_action", text

        if re.fullmatch(
            r"(?:get|generate|create)"
            r" (?:a |the )?"
            r"(?:direct )?"
            r"download link",
            text,
        ):
            return True, "link_action", text

        if re.fullmatch(
            r"(?:start|continue)"
            r"(?: to)?"
            r" download(?:ing)?"
            r"(?: this| your| the)?"
            r"(?: file)?",
            text,
        ):
            return True, "start_action", text

        if re.fullmatch(
            r"save"
            r"(?: this| your| the)?"
            r" file"
            r"(?: to (?:your |this )?device)?",
            text,
        ):
            return True, "save_action", text

    return False, "unknown_label", ""

class DiskwalaResolver:

    WAIT_SECONDS = 25

    def __init__(self, previous_url=None):
        self.previous_url = previous_url

    @staticmethod
    def validate_share_url(url):
        if not _is_http_url(url):
            return False

        try:
            parsed = urlsplit(url.strip())

            return (
                _host_matches(parsed.hostname)
                and parsed.port in (None, 80, 443)
            )

        except (ValueError, TypeError):
            return False

    async def resolve_with_browser(self, share_url):
        try:
            from playwright.async_api import (
                async_playwright,
                Error as PlaywrightError,
                TimeoutError as PlaywrightTimeoutError,
            )
        except ImportError as exc:
            raise ResolveError(
                "Chromium support is missing. [R13-11]"
            ) from exc

        candidates = {}
        attachments = {}
        failed_urls = set()
        pending = set()
        metadata_statuses = []

        stats = {
            "responses": 0,
            "parsed": 0,
            "invalid_json": 0,
            "application_error": 0,
            "file_nodes": 0,
            "url_fields": 0,
            "invalid_urls": 0,
            "processing_errors": 0,
        }

        wait_seconds = _env_int(
            "DW_BROWSER_WAIT",
            self.WAIT_SECONDS,
            8,
            45,
        )

        log.info(
            "V13 RESOLVER START | host=%s refresh=%s wait=%d",
            _safe_host(share_url),
            bool(self.previous_url),
            wait_seconds,
        )

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=True,
                args=[
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            )

            context = await browser.new_context(
                user_agent=USER_AGENT,
                java_script_enabled=True,
                ignore_https_errors=False,
                accept_downloads=False,
                viewport={
                    "width": 1366,
                    "height": 768,
                },
            )

            page = await context.new_page()

            async def process_response(response):
                try:
                    url = response.url
                    status = response.status

                    request = response.request
                    method = request.method.upper()
                    resource_type = request.resource_type

                    headers = response.headers

                    mime = (
                        headers.get("content-type", "")
                        .split(";")[0]
                        .strip()
                        .lower()
                    )

                    first_party = _host_matches(
                        _safe_host(url)
                    )

                    is_metadata = (
                        first_party
                        and _is_temp_info_url(url)
                        and method in ("GET", "POST")
                    )

                    if is_metadata:
                        metadata_statuses.append(status)
                        stats["responses"] += 1

                        log.info(
                            "V13 METADATA RESPONSE | "
                            "status=%d method=%s mime=%s",
                            status,
                            method,
                            mime or "unknown",
                        )

                    if method not in ("GET", "POST"):
                        return

                    if status >= 400:
                        failed_urls.add(url)

                        if (
                            is_metadata
                            or resource_type == "media"
                        ):
                            log.warning(
                                "V13 HTTP REJECTED | "
                                "status=%d resource=%s metadata=%s",
                                status,
                                resource_type,
                                is_metadata,
                            )

                        return

                    if not 200 <= status < 300:
                        return

                    failed_urls.discard(url)

                    disposition = headers.get(
                        "content-disposition",
                        "",
                    ).lower()

                    if (
                        first_party
                        and method == "GET"
                        and status in (200, 206)
                        and disposition.startswith("attachment")
                        and _valid_file_url(url, share_url)
                        and mime not in (
                            "text/html",
                            "application/json",
                            "application/xhtml+xml",
                        )
                        and headers.get("content-length") != "0"
                    ):
                        attachments[url] = {
                            "headers": dict(headers),
                            "status": status,
                        }

                        log.info(
                            "V13 ATTACHMENT FOUND | status=%d",
                            status,
                        )

                        return

                    is_json = (
                        first_party
                        and resource_type in ("xhr", "fetch")
                        and "json" in mime
                    )

                    if not (is_metadata or is_json):
                        return

                    length = headers.get("content-length", "")

                    if (
                        length.isdigit()
                        and int(length) > MAX_METADATA_BYTES
                    ):
                        if is_metadata:
                            log.warning(
                                "V13 METADATA TOO LARGE"
                            )
                        return

                    try:
                        async with asyncio.timeout(10):
                            raw = await response.body()

                        if len(raw) > MAX_METADATA_BYTES:
                            return

                        payload = json.loads(
                            raw.decode("utf-8-sig")
                        )

                        payload = _decode_json(payload)

                        payload = _normalize_payload(payload)

                    except (
                        ValueError,
                        UnicodeError,
                        PlaywrightError,
                        TimeoutError,
                        RecursionError,
                    ) as exc:
                        if is_metadata:
                            stats["invalid_json"] += 1

                            log.warning(
                                "V13 METADATA PARSE FAILED | "
                                "error=%s mime=%s",
                                type(exc).__name__,
                                mime or "unknown",
                            )

                        return

                    if not isinstance(payload, (dict, list)):
                        if is_metadata:
                            stats["invalid_json"] += 1

                            log.warning(
                                "V13 UNSUPPORTED METADATA | type=%s",
                                type(payload).__name__,
                            )

                        return

                    if is_metadata:
                        stats["parsed"] += 1

                    if isinstance(payload, dict):
                        if (
                            payload.get("success") is False
                            or payload.get("status") is False
                        ):
                            if is_metadata:
                                stats["application_error"] += 1

                                log.warning(
                                    "V13 APPLICATION ERROR | "
                                    "success_false=%s status_false=%s",
                                    payload.get("success") is False,
                                    payload.get("status") is False,
                                )

                            return


                    if (
                        first_party
                        and not is_metadata
                        and isinstance(payload, dict)
                    ):
                        v15_known_fields = {
                            "data",
                            "result",
                            "file",
                            "fileInfo",
                            "download",
                            "downloadUrl",
                            "download_url",
                            "downloadLink",
                            "url",
                            "link",
                            "href",
                            "signedUrl",
                            "signed_url",
                            "presignedUrl",
                            "success",
                            "status",
                            "error",
                            "message",
                            "access",
                            "canDownload",
                            "downloadAllowed",
                        }

                        v15_keys = sorted(
                            key
                            for key in payload
                            if key in v15_known_fields
                        )

                        log.info(
                            "V15 OTHER JSON | "
                            "fields=%s total=%d",
                            ",".join(v15_keys) or "other",
                            len(payload),
                        )

                    nodes = list(_file_nodes(payload))

                    if (
                        is_metadata
                        and len(nodes) == 1
                        and isinstance(nodes[0], dict)
                    ):
                        v16_file_info.clear()

                        v16_file_info.update(nodes[0])

                        log.info(
                            "V16 FILE METADATA SAVED | "
                            "has_name=%s has_size=%s",
                            bool(v16_file_info.get("name")),
                            bool(v16_file_info.get("size")),
                        )

                    # =========================================
                    # V13.1 SAFE METADATA DIAGNOSTICS
                    # =========================================

                    diagnostic_url_keys = tuple(
                        dict.fromkeys(
                            DIRECT_URL_KEYS + (
                                "downloadUri",
                                "download_uri",
                                "downloadHref",
                                "download_href",
                                "directDownloadURL",
                                "directDownloadLink",
                                "direct_download_link",
                                "fileDownloadUrl",
                                "fileDownloadURL",
                                "file_download_url",
                                "fileDownloadLink",
                                "file_download_link",
                                "fileUri",
                                "file_uri",
                                "signedUrl",
                                "signedURL",
                                "signed_url",
                                "presignedUrl",
                                "presignedURL",
                                "presigned_url",
                            )
                        )
                    )

                    def safe_field_names(data):
                        if not isinstance(data, dict):
                            return []

                        return sorted(
                            key
                            for key in data.keys()
                            if isinstance(key, str)
                            and re.fullmatch(
                                r"[A-Za-z_][A-Za-z0-9_]{0,39}",
                                key,
                            )
                        )[:60]

                    if is_metadata:

                        if isinstance(payload, dict):
                            log.info(
                                "V13.1 METADATA ROOT KEYS | %s",
                                ", ".join(
                                    safe_field_names(payload)
                                ) or "none",
                            )

                        for index, node in enumerate(
                            nodes[:5],
                            start=1,
                        ):
                            if not isinstance(node, dict):
                                continue

                            fields = safe_field_names(node)

                            log.info(
                                "V13.1 FILE KEYS | node=%d keys=%s",
                                index,
                                ", ".join(fields) or "none",
                            )

                            field_types = []

                            for key in fields:
                                value = node.get(key)

                                field_types.append(
                                    f"{key}:{type(value).__name__}"
                                )

                            log.info(
                                "V13.1 FIELD TYPES | node=%d %s",
                                index,
                                ", ".join(field_types),
                            )

                            for key in fields:
                                value = node.get(key)

                                if not isinstance(value, dict):
                                    continue

                                log.info(
                                    "V13.1 NESTED KEYS | "
                                    "parent=%s keys=%s",
                                    key,
                                    ", ".join(
                                        safe_field_names(value)
                                    ) or "none",
                                )

                    recognized_fields = sorted({
                        key
                        for node in nodes
                        for key in diagnostic_url_keys
                        if key in node
                    })

                    found = list(
                        _file_candidates(
                            payload,
                            share_url,
                            url,
                        )
                    )

                    if is_metadata:
                        log.info(
                            "V13.1 EXTRACTION RESULT | "
                            "nodes=%d fields=%d candidates=%d",
                            len(nodes),
                            len(recognized_fields),
                            len(found),
                        )

                    if is_metadata:
                        stats["file_nodes"] += len(nodes)

                        stats["url_fields"] += len(
                            recognized_fields
                        )

                        if recognized_fields and not found:
                            stats["invalid_urls"] += 1

                        log.info(
                            "V13 METADATA ANALYSIS | "
                            "type=%s file_nodes=%d "
                            "url_fields=%s candidates=%d",
                            type(payload).__name__,
                            len(nodes),
                            ",".join(recognized_fields) or "none",
                            len(found),
                        )

                    for candidate in found:
                        direct_url = candidate["url"]

                        # Restrict unrelated JSON responses.
                        if not is_metadata:
                            if (
                                candidate["field"]
                                not in EXPLICIT_URL_KEYS
                                and not any(
                                    isinstance(node.get(key), dict)
                                    for node in _walk(payload)
                                    for key in FILE_CONTAINER_KEYS
                                )
                            ):
                                continue

                        priority = candidate["priority"]

                        if not is_metadata:
                            priority += 30

                        if direct_url == self.previous_url:
                            priority += 200

                        existing = candidates.get(direct_url)

                        if (
                            existing
                            and existing["priority"] <= priority
                        ):
                            continue

                        normalized_info = dict(
                            candidate["info"]
                        )

                        normalized_info[
                            candidate["field"]
                        ] = direct_url

                        candidates[direct_url] = {
                            "priority": priority,
                            "payload": {
                                "fileInfo": normalized_info,
                            },
                            "field": candidate["field"],
                        }

                    if found:
                        log.info(
                            "V13 FILE CANDIDATES | count=%d",
                            len(found),
                        )

                except asyncio.CancelledError:
                    raise

                except Exception as exc:
                    stats["processing_errors"] += 1

                    log.warning(
                        "V13 RESPONSE PROCESSING ERROR | type=%s",
                        type(exc).__name__,
                    )

            def on_response(response):
                task = asyncio.create_task(
                    process_response(response)
                )

                pending.add(task)
                task.add_done_callback(pending.discard)

            def has_result():
                return any(
                    url not in failed_urls
                    for url in candidates
                ) or any(
                    url not in failed_urls
                    for url in attachments
                )

            async def wait_for_result(seconds):
                loop = asyncio.get_running_loop()
                deadline = loop.time() + seconds

                while loop.time() < deadline:
                    if has_result():
                        return True

                    await asyncio.sleep(0.25)

                return has_result()

            # DISKWALA_BROWSER_RECOVERY_V15

            log.info(
                "V15 BROWSER RECOVERY ACTIVE"
            )

            # DISKWALA_BROWSER_RECOVERY_V16

            log.info("V16 BROWSER RECOVERY ACTIVE")
            log.info("V17 BROWSER RECOVERY ACTIVE")
            log.info("V18.1 BROWSER RECOVERY ACTIVE")

            v16_file_info = {}

            v16_scan_count = 0

            v16_successful_clicks = 0

            v16_failed_clicks = 0

            v16_download_urls = set()

            v16_last_scan = {}

            v16_seen_http_errors = set()

            v16_click_attempts = {}

            v16_action_pages = set()


            def v16_allowed_url(value):
                try:
                    parsed = urlsplit(value)

                    return (
                        parsed.scheme == "https"
                        and parsed.hostname is not None
                        and parsed.username is None
                        and parsed.password is None
                        and parsed.port in (None, 443)
                        and _host_matches(parsed.hostname)
                    )

                except (ValueError, TypeError, AttributeError):
                    return False


            def v16_store_candidate(value, source):
                """
                Add a validated download URL to the original resolver.

                Never manufacture a URL from a file identifier.
                """

                if not isinstance(value, str):
                    return False

                value = value.strip()

                if not value or len(value) > 32768:
                    return False

                if value in failed_urls:
                    return False

                if value in v16_download_urls:
                    return False

                try:
                    if not _valid_file_url(value, share_url):
                        log.info(
                            "V16 DOWNLOAD URL REJECTED | source=%s",
                            source,
                        )
                        return False

                    if not v16_file_info:
                        log.info(
                            "V16 DOWNLOAD URL SKIPPED | "
                            "missing file metadata"
                        )
                        return False

                    info = dict(v16_file_info)

                    info["download_url"] = value

                    priority = 15

                    if value == self.previous_url:
                        priority += 200

                    existing = candidates.get(value)

                    if existing is None or existing["priority"] > priority:
                        candidates[value] = {
                            "priority": priority,
                            "payload": {
                                "fileInfo": info,
                            },
                            "field": "download_url",
                        }

                    v16_download_urls.add(value)

                    log.info(
                        "V16 DOWNLOAD URL ACCEPTED | "
                        "source=%s candidates=%d",
                        source,
                        len(candidates),
                    )

                    return True

                except Exception as exc:
                    log.warning(
                        "V16 URL PROCESSING ERROR | type=%s",
                        type(exc).__name__,
                    )

                    return False


            def v16_http_diagnostic(response):
                """
                Classify first-party HTTP failures.

                Do not log complete URLs, query strings, tokens,
                cookies, file IDs or response body values.
                """

                try:
                    if response.status < 400:
                        return

                    if not _host_matches(_safe_host(response.url)):
                        return

                    path = urlsplit(response.url).path.lower()

                    categories = (
                        "download",
                        "file",
                        "share",
                        "session",
                        "auth",
                        "account",
                        "user",
                        "config",
                        "token",
                        "payment",
                        "subscription",
                    )

                    category = next(
                        (
                            item
                            for item in categories
                            if item in path
                        ),
                        "other",
                    )

                    key = (
                        response.status,
                        response.request.method,
                        category,
                    )

                    if key in v16_seen_http_errors:
                        return

                    v16_seen_http_errors.add(key)

                    log.warning(
                        "V16 FIRST PARTY HTTP ERROR | "
                        "status=%d method=%s category=%s",
                        response.status,
                        response.request.method,
                        category,
                    )

                except Exception as exc:
                    log.warning(
                        "V16 HTTP DIAGNOSTIC ERROR | type=%s",
                        type(exc).__name__,
                    )

            v15_seen_actions = set()
            v15_download_events = 0
            v15_observed_pages = set()


            def v15_allowed_page(current_page):
                try:
                    parsed = urlsplit(current_page.url)

                    return (
                        parsed.scheme == "https"
                        and parsed.port in (None, 443)
                        and _host_matches(parsed.hostname)
                    )

                except (ValueError, TypeError, AttributeError):
                    return False


            def v15_download_received(download):
                nonlocal v15_download_events

                v15_download_events += 1

                try:
                    value = download.url

                    first_party = _host_matches(
                        _safe_host(value)
                    )

                    log.info(
                        "V15 DOWNLOAD EVENT | "
                        "first_party=%s count=%d",
                        first_party,
                        v15_download_events,
                    )

                    source_page = download.page

                    if id(source_page) not in v16_action_pages:
                        log.info(
                            "V16 DOWNLOAD EVENT SKIPPED | "
                            "unrelated page"
                        )
                        return

                    if not v15_allowed_page(source_page):
                        log.info(
                            "V16 DOWNLOAD EVENT SKIPPED | "
                            "untrusted page"
                        )
                        return

                    if not isinstance(value, str):
                        return

                    if value.startswith("blob:"):
                        log.info(
                            "V16 BLOB DOWNLOAD DETECTED | "
                            "no reusable HTTP URL"
                        )
                        return

                    if not value.startswith("https://"):
                        return

                    v16_store_candidate(
                        value,
                        "browser_download",
                    )

                except Exception as exc:
                    log.warning(
                        "V16 DOWNLOAD EVENT ERROR | type=%s",
                        type(exc).__name__,
                    )


            def v15_register_page(current_page):
                page_id = id(current_page)

                if page_id in v15_observed_pages:
                    return

                v15_observed_pages.add(page_id)

                current_page.on(
                    "download",
                    v15_download_received,
                )

                log.info(
                    "V15 PAGE REGISTERED | count=%d",
                    len(v15_observed_pages),
                )


            def v15_request_failed(request):
                try:
                    resource = request.resource_type

                    if resource not in (
                        "xhr",
                        "fetch",
                        "document",
                        "media",
                    ):
                        return

                    first_party = _host_matches(
                        _safe_host(request.url)
                    )

                    log.warning(
                        "V15 REQUEST FAILED | "
                        "method=%s resource=%s first_party=%s",
                        request.method,
                        resource,
                        first_party,
                    )

                except Exception:
                    pass


            def v15_response_received(response):
                try:
                    request = response.request

                    resource = request.resource_type

                    status = response.status

                    first_party = _host_matches(
                        _safe_host(response.url)
                    )

                    if status >= 400:
                        log.warning(
                            "V15 HTTP ERROR | "
                            "status=%d method=%s resource=%s "
                            "first_party=%s metadata=%s",
                            status,
                            request.method,
                            resource,
                            first_party,
                            _is_temp_info_url(response.url),
                        )

                    elif (
                        first_party
                        and resource in (
                            "xhr",
                            "fetch",
                            "document",
                            "media",
                        )
                    ):
                        mime = (
                            response.headers
                            .get("content-type", "")
                            .split(";")[0]
                            .strip()
                            .lower()
                        )

                        if not re.fullmatch(
                            r"[a-z0-9.+-]+/[a-z0-9.+-]+",
                            mime,
                        ):
                            mime = "unknown"

                        log.info(
                            "V15 NETWORK RESPONSE | "
                            "status=%d method=%s resource=%s "
                            "mime=%s metadata=%s",
                            status,
                            request.method,
                            resource,
                            mime,
                            _is_temp_info_url(response.url),
                        )

                except Exception as exc:
                    log.warning(
                        "V15 NETWORK DIAGNOSTIC ERROR | type=%s",
                        type(exc).__name__,
                    )

                # Preserve original V13 response processing,
                # including URL checks and attachment handling.
                v16_http_diagnostic(response)

                on_response(response)


            async def v15_click_download(current_page):
                nonlocal v16_scan_count
                nonlocal v16_successful_clicks
                nonlocal v16_failed_clicks

                if current_page.is_closed():
                    return False

                if not v15_allowed_page(current_page):
                    return False

                if has_result():
                    return False

                if not v16_file_info:
                    return False

                if loop.time() >= deadline:
                    return False

                if len(v15_seen_actions) >= 4:
                    return False

                v16_scan_count += 1

                frames = list(current_page.frames)

                for frame in frames[:10]:

                    if loop.time() >= deadline:
                        return False

                    if has_result():
                        return False

                    if frame.is_detached():
                        continue

                    if not v16_allowed_url(frame.url):
                        continue

                    try:
                        controls = frame.locator(
                            "button, "
                            "a[href], "
                            "[role='button'], "
                            "[role='link'], "
                            "input[type='button'], "
                            "input[type='submit'], "
                            "[data-testid*='download' i], "
                            "[aria-label*='download' i], "
                            "[title*='download' i], "
                            "[download], "
                            "[onclick], "
                            "[tabindex='0']"
                        )

                        # Obtain all relevant control information in one
                        # browser evaluation instead of reading individual
                        # locators with 500 ms timeouts.

                        results = await controls.evaluate_all(
                            'elements => {\n    const inspect = \n(el) => {\n    if (!el || !el.isConnected) {\n        return null;\n    }\n\n    const style = window.getComputedStyle(el);\n    const rect = el.getBoundingClientRect();\n\n    if (\n        style.display === "none" ||\n        style.visibility === "hidden" ||\n        Number(style.opacity) === 0 ||\n        rect.width < 2 ||\n        rect.height < 2 ||\n        el.closest("[hidden],[inert]")\n    ) {\n        return null;\n    }\n\n    const tag = el.tagName.toLowerCase();\n\n    const role = (\n        el.getAttribute("role") || ""\n    ).toLowerCase();\n\n    const hasClick = (\n        typeof el.onclick === "function" ||\n        el.hasAttribute("onclick")\n    );\n\n    const pointer = style.cursor === "pointer";\n\n    const interactive = (\n        tag === "button" ||\n        (\n            tag === "input" &&\n            ["submit", "button"].includes(el.type)\n        ) ||\n        (\n            tag === "a" &&\n            el.hasAttribute("href")\n        ) ||\n        role === "button" ||\n        role === "link" ||\n        hasClick ||\n        (\n            pointer &&\n            el.tabIndex === 0\n        )\n    );\n\n    const nested = el.querySelectorAll(\n        "button,a[href],[role=\'button\']," +\n        "[role=\'link\'],input[type=\'submit\']"\n    ).length;\n\n    const disabled = Boolean(\n        el.disabled ||\n        el.matches(":disabled") ||\n        el.hasAttribute("disabled") ||\n        el.getAttribute("aria-disabled") === "true" ||\n        el.closest(\'[aria-disabled="true"]\') ||\n        style.pointerEvents === "none"\n    );\n\n    const labelledBy = (\n        el.getAttribute("aria-labelledby") || ""\n    )\n        .split(/\\s+/)\n        .filter(Boolean)\n        .map(id => {\n            const node = document.getElementById(id);\n            return node ? node.textContent : "";\n        })\n        .join(" ");\n\n    const values = [\n        el.innerText || "",\n        el.getAttribute("aria-label") || "",\n        el.getAttribute("title") || "",\n        el.getAttribute("value") || "",\n        labelledBy || ""\n    ];\n\n    const labels = values.map(\n        value => String(value || "")\n            .replace(/\\s+/g, " ")\n            .trim()\n            .slice(0, 180)\n    );\n\n    return {\n        tag: tag,\n        labels: labels,\n        href: el.getAttribute("href") || "",\n        disabled: disabled,\n        interactive: interactive,\n        nested: nested,\n        pointer: pointer,\n        onclick: hasClick,\n        role: role\n    };\n}\n;\n    const result = [];\n    for (let i = 0; i < elements.length; i++) {\n        const item = inspect(elements[i]);\n        if (!item) continue;\n        item.index = i;\n        result.push(item);\n        if (result.length >= 500) break;\n    }\n    return result;\n}'
                        )

                    except PlaywrightError as exc:
                        log.info(
                            "V16 FRAME SCAN ERROR | type=%s",
                            type(exc).__name__,
                        )
                        continue

                    if not isinstance(results, list):
                        continue

                    matched = []

                    download_like = 0
                    disabled_count = 0
                    rejected_count = 0

                    filename = str(
                        v16_file_info.get("name")
                        or v16_file_info.get("fileName")
                        or ""
                    )

                    for item in results:

                        if not isinstance(item, dict):
                            continue

                        labels = item.get("labels", [])

                        if not isinstance(labels, list):
                            continue

                        combined = " ".join(
                            _v17_normalize(label)
                            for label in labels
                            if isinstance(label, str)
                        )

                        if not re.search(
                            r"\b(?:download|downloading)\b"
                            r"|\b(?:save|get) (?:this |the )?file\b"
                            r"|\bsave to (?:your )?device\b",
                            combined,
                        ):
                            continue

                        download_like += 1

                        tag = item.get("tag", "unknown")

                        if tag not in {
                            "button",
                            "a",
                            "input",
                            "div",
                            "span",
                        }:
                            tag = "other"

                        summary = _v17_safe_label_summary(labels)

                        if item.get("disabled"):

                            disabled_count += 1

                            log.info(
                                "V18 CONTROL | tag=%s "
                                "status=disabled labels=%s",
                                tag,
                                summary,
                            )

                            continue

                        if not item.get("interactive"):

                            rejected_count += 1

                            log.info(
                                "V18 CONTROL | tag=%s "
                                "status=rejected reason=not_interactive "
                                "pointer=%s onclick=%s labels=%s",
                                tag,
                                item.get("pointer"),
                                item.get("onclick"),
                                summary,
                            )

                            continue

                        if item.get("nested", 0) > 0:

                            rejected_count += 1

                            log.info(
                                "V18 CONTROL | tag=%s "
                                "status=rejected reason=parent_container "
                                "nested=%d labels=%s",
                                tag,
                                item.get("nested", 0),
                                summary,
                            )

                            continue

                        accepted, reason, recognized = (
                            _v17_classify_control(
                                labels,
                                filename,
                            )
                        )

                        if not accepted:

                            rejected_count += 1

                            log.info(
                                "V18 CONTROL | tag=%s "
                                "status=rejected reason=%s "
                                "interactive=%s pointer=%s "
                                "onclick=%s words=%d labels=%s",
                                tag,
                                reason,
                                item.get("interactive"),
                                item.get("pointer"),
                                item.get("onclick"),
                                len(combined.split()),
                                summary,
                            )

                            continue

                        href = item.get("href", "")

                        if not isinstance(href, str):

                            rejected_count += 1

                            continue

                        if href:

                            try:

                                destination = urljoin(
                                    frame.url,
                                    href,
                                )

                                if not v16_allowed_url(destination):

                                    rejected_count += 1

                                    log.info(
                                        "V18 CONTROL | tag=%s "
                                        "status=rejected "
                                        "reason=destination_not_allowed",
                                        tag,
                                    )

                                    continue

                            except (
                                ValueError,
                                TypeError,
                                AttributeError,
                            ):

                                rejected_count += 1

                                continue

                        log.info(
                            "V18 CONTROL | tag=%s "
                            "status=accepted reason=%s labels=%s",
                            tag,
                            reason,
                            summary,
                        )

                        matched.append(item)

                    if len(matched) > 1:

                        log.warning(
                            "V18 AMBIGUOUS CONTROLS | count=%d",
                            len(matched),
                        )

                        rejected_count += len(matched)

                        matched.clear()

                    log.info(
                        "V18 MATCH SUMMARY | "
                        "download_like=%d accepted=%d "
                        "disabled=%d rejected=%d",
                        download_like,
                        len(matched),
                        disabled_count,
                        rejected_count,
                    )

                    scan_state = (
                        len(results),
                        download_like,
                        len(matched),
                        disabled_count,
                        rejected_count,
                    )

                    frame_identity = id(frame)

                    if v16_last_scan.get(frame_identity) != scan_state:

                        v16_last_scan[frame_identity] = scan_state

                        log.info(
                            "V16 CONTROL SCAN | "
                            "visible=%d download_like=%d "
                            "matched=%d disabled=%d rejected=%d",
                            len(results),
                            download_like,
                            len(matched),
                            disabled_count,
                            rejected_count,
                        )

                    for item in matched:

                        if has_result():
                            return False

                        remaining = deadline - loop.time()

                        if remaining <= 0:
                            return False

                        if current_page.is_closed():
                            return False

                        if not v15_allowed_page(current_page):
                            return False

                        if not v16_allowed_url(frame.url):
                            continue

                        index = item["index"]

                        identity = (
                            id(current_page),
                            frame.url,
                            item["tag"],
                            tuple(item.get("labels", [])),
                            item.get("href", ""),
                        )

                        if identity in v15_seen_actions:
                            continue

                        attempts = v16_click_attempts.get(
                            identity,
                            0,
                        )

                        if attempts >= 2:
                            continue

                        handle = None

                        try:
                            element = controls.nth(index)

                            handle = await element.element_handle(
                                timeout=max(
                                    1,
                                    min(
                                        1000,
                                        int(remaining * 1000),
                                    ),
                                )
                            )

                            if handle is None:
                                continue

                            # Confirm that the DOM has not replaced the
                            # selected control with a different element.

                            current = await handle.evaluate(
                                '\n(el) => {\n    if (!el || !el.isConnected) {\n        return null;\n    }\n\n    const style = window.getComputedStyle(el);\n    const rect = el.getBoundingClientRect();\n\n    if (\n        style.display === "none" ||\n        style.visibility === "hidden" ||\n        Number(style.opacity) === 0 ||\n        rect.width < 2 ||\n        rect.height < 2 ||\n        el.closest("[hidden],[inert]")\n    ) {\n        return null;\n    }\n\n    const tag = el.tagName.toLowerCase();\n\n    const role = (\n        el.getAttribute("role") || ""\n    ).toLowerCase();\n\n    const hasClick = (\n        typeof el.onclick === "function" ||\n        el.hasAttribute("onclick")\n    );\n\n    const pointer = style.cursor === "pointer";\n\n    const interactive = (\n        tag === "button" ||\n        (\n            tag === "input" &&\n            ["submit", "button"].includes(el.type)\n        ) ||\n        (\n            tag === "a" &&\n            el.hasAttribute("href")\n        ) ||\n        role === "button" ||\n        role === "link" ||\n        hasClick ||\n        (\n            pointer &&\n            el.tabIndex === 0\n        )\n    );\n\n    const nested = el.querySelectorAll(\n        "button,a[href],[role=\'button\']," +\n        "[role=\'link\'],input[type=\'submit\']"\n    ).length;\n\n    const disabled = Boolean(\n        el.disabled ||\n        el.matches(":disabled") ||\n        el.hasAttribute("disabled") ||\n        el.getAttribute("aria-disabled") === "true" ||\n        el.closest(\'[aria-disabled="true"]\') ||\n        style.pointerEvents === "none"\n    );\n\n    const labelledBy = (\n        el.getAttribute("aria-labelledby") || ""\n    )\n        .split(/\\s+/)\n        .filter(Boolean)\n        .map(id => {\n            const node = document.getElementById(id);\n            return node ? node.textContent : "";\n        })\n        .join(" ");\n\n    const values = [\n        el.innerText || "",\n        el.getAttribute("aria-label") || "",\n        el.getAttribute("title") || "",\n        el.getAttribute("value") || "",\n        labelledBy || ""\n    ];\n\n    const labels = values.map(\n        value => String(value || "")\n            .replace(/\\s+/g, " ")\n            .trim()\n            .slice(0, 180)\n    );\n\n    return {\n        tag: tag,\n        labels: labels,\n        href: el.getAttribute("href") || "",\n        disabled: disabled,\n        interactive: interactive,\n        nested: nested,\n        pointer: pointer,\n        onclick: hasClick,\n        role: role\n    };\n}\n'
                            )

                            if not current:
                                continue

                            if current.get('disabled'):
                                continue

                            if not current.get('interactive'):
                                continue

                            if current.get('nested', 0) > 0:
                                continue

                            if current["tag"] != item["tag"]:
                                continue

                            if current["href"] != item["href"]:
                                continue

                            if current["labels"] != item["labels"]:
                                continue

                            if not await handle.is_visible():
                                continue

                            if not await handle.is_enabled():
                                continue

                            if not v15_allowed_page(current_page):
                                return False

                            if not v16_allowed_url(frame.url):
                                continue

                            if has_result():
                                return False

                            remaining = deadline - loop.time()

                            if remaining <= 0:
                                return False

                            v16_click_attempts[identity] = attempts + 1

                            v16_action_pages.add(id(current_page))

                            log.info(
                                "V15 DOWNLOAD ACTION | "
                                "V16 attempting element=%s attempt=%d",
                                item["tag"],
                                attempts + 1,
                            )

                            await handle.click(
                                timeout=max(
                                    1,
                                    min(
                                        5000,
                                        int(remaining * 1000),
                                    ),
                                )
                            )

                            v15_seen_actions.add(identity)

                            v16_successful_clicks += 1

                            log.info(
                                "V16 CLICK SUCCESS | "
                                "element=%s total=%d",
                                item["tag"],
                                v16_successful_clicks,
                            )

                            return True

                        except PlaywrightError as exc:

                            v16_failed_clicks += 1

                            log.warning(
                                "V16 CLICK FAILED | "
                                "type=%s total=%d",
                                type(exc).__name__,
                                v16_failed_clicks,
                            )

                            if has_result():
                                return True

                            continue

                        except (TypeError, ValueError, KeyError) as exc:

                            log.warning(
                                "V16 CONTROL ERROR | type=%s",
                                type(exc).__name__,
                            )

                            continue

                        finally:
                            if handle is not None:
                                try:
                                    await handle.dispose()
                                except PlaywrightError:
                                    pass

                return False


            v15_register_page(page)

            context.on(
                "page",
                v15_register_page,
            )

            context.on(
                "requestfailed",
                v15_request_failed,
            )

            context.on(
                "response",
                v15_response_received,
            )

            try:
                result = await page.goto(
                    share_url,
                    wait_until="domcontentloaded",
                    timeout=30_000,
                )

                if result is not None:
                    status = result.status

                    log.info(
                        "V15 SHARE PAGE | status=%d",
                        status,
                    )

                    if status in (404, 410):
                        raise ResolveError(
                            "The DiskWala share link is unavailable. "
                            "[R13-404]"
                        )

                    if status in (401, 403):
                        raise ResolveError(
                            "DiskWala denied access to this file. "
                            "[R13-403]"
                        )

                    if status == 429:
                        raise ResolveError(
                            "DiskWala is rate limiting requests. "
                            "Please try again later. [R13-429]"
                        )

                    if status >= 500:
                        raise ResolveError(
                            "DiskWala is temporarily unavailable. "
                            "[R13-500]"
                        )

                loop = asyncio.get_running_loop()

                deadline = loop.time() + wait_seconds

                initial_wait = min(
                    2,
                    max(0, deadline - loop.time()),
                )

                if initial_wait:
                    await wait_for_result(initial_wait)

                next_action_check = loop.time()

                metadata_reported = False

                while loop.time() < deadline:
                    if has_result():
                        break

                    if (
                        metadata_statuses
                        and metadata_statuses[-1]
                        in (401, 403, 404, 410, 429)
                    ):
                        break

                    if (
                        stats["application_error"]
                        and not pending
                    ):
                        break

                    if (
                        stats["file_nodes"] > 0
                        and not stats["url_fields"]
                        and not metadata_reported
                    ):
                        metadata_reported = True

                        log.info(
                            "V15 METADATA ONLY | "
                            "Waiting for a separate download response"
                        )

                    if (
                        loop.time() >= next_action_check
                        and len(v15_seen_actions) < 4
                    ):
                        clicked = False

                        for current_page in list(context.pages):
                            if current_page.is_closed():
                                continue

                            if not v15_allowed_page(current_page):
                                continue

                            remaining = deadline - loop.time()

                            if remaining <= 0:
                                break

                            try:
                                clicked = await v15_click_download(current_page)

                            except TimeoutError:
                                clicked = False

                            except PlaywrightError:
                                clicked = False

                            if clicked:
                                break

                        next_action_check = (
                            loop.time() + (2.5 if clicked else 1.5)
                        )

                    await asyncio.sleep(
                        min(
                            0.25,
                            max(0, deadline - loop.time()),
                        )
                    )

                if has_result():
                    await asyncio.sleep(0.75)

                log.info(
                    "V16 FINAL SUMMARY | "
                    "scans=%d clicks=%d failed_clicks=%d "
                    "download_events=%d download_urls=%d "
                    "candidates=%d attachments=%d",
                    v16_scan_count,
                    v16_successful_clicks,
                    v16_failed_clicks,
                    v15_download_events,
                    len(v16_download_urls),
                    len(candidates),
                    len(attachments),
                )

                log.info(
                    "V15 BROWSER SUMMARY | "
                    "pages=%d actions=%d download_events=%d "
                    "metadata=%d candidates=%d attachments=%d "
                    "http_rejected=%d",
                    len(v15_observed_pages),
                    len(v15_seen_actions),
                    v15_download_events,
                    stats["responses"],
                    len(candidates),
                    len(attachments),
                    len(failed_urls),
                )

                context.remove_listener(
                    "response",
                    v15_response_received,
                )

                context.remove_listener(
                    "requestfailed",
                    v15_request_failed,
                )

                context.remove_listener(
                    "page",
                    v15_register_page,
                )

                for current_page in list(context.pages):
                    try:
                        current_page.remove_listener(
                            "download",
                            v15_download_received,
                        )
                    except PlaywrightError:
                        pass

                # Wait for in-flight metadata parsing tasks.
                if pending:
                    await asyncio.wait(
                        tuple(pending),
                        timeout=5,
                    )

                log.info(
                    "V13 RESULT | metadata=%d parsed=%d "
                    "file_nodes=%d url_fields=%d "
                    "candidates=%d attachments=%d "
                    "invalid_json=%d application_error=%d "
                    "invalid_urls=%d processing_errors=%d "
                    "http_rejected=%d",
                    stats["responses"],
                    stats["parsed"],
                    stats["file_nodes"],
                    stats["url_fields"],
                    len(candidates),
                    len(attachments),
                    stats["invalid_json"],
                    stats["application_error"],
                    stats["invalid_urls"],
                    stats["processing_errors"],
                    len(failed_urls),
                )

                # Select valid metadata URLs first.
                options = sorted(
                    candidates.items(),
                    key=lambda item: item[1]["priority"],
                )

                for direct_url, candidate in options:
                    if direct_url in failed_urls:
                        continue

                    if not _valid_file_url(
                        direct_url,
                        share_url,
                    ):
                        continue

                    cookies = await context.cookies(
                        [direct_url]
                    )

                    response_headers = attachments.get(
                        direct_url,
                        {},
                    ).get("headers", {})

                    log.info(
                        "V13 URL SELECTED | field=%s "
                        "changed=%s",
                        candidate["field"],
                        direct_url != self.previous_url,
                    )

                    return _build_item(
                        share_url=share_url,
                        payload=candidate["payload"],
                        direct_url=direct_url,
                        response_headers=response_headers,
                        cookies=cookies,
                    )

                # Verified attachment fallback.
                for direct_url, observed in attachments.items():
                    if direct_url in failed_urls:
                        continue

                    if not _valid_file_url(
                        direct_url,
                        share_url,
                    ):
                        continue

                    headers = observed["headers"]

                    filename = unquote(
                        urlsplit(direct_url).path
                    ).rsplit("/", 1)[-1]

                    info = {
                        "name": _safe_filename(filename),
                        "url": direct_url,
                        "mimeType": headers.get(
                            "content-type",
                            "",
                        ),
                    }

                    if observed["status"] == 200:
                        length = _positive_size(
                            headers.get("content-length")
                        )

                        if length:
                            info["size"] = length

                    cookies = await context.cookies(
                        [direct_url]
                    )

                    log.info(
                        "V13 ATTACHMENT SELECTED"
                    )

                    return _build_item(
                        share_url=share_url,
                        payload={"fileInfo": info},
                        direct_url=direct_url,
                        response_headers=headers,
                        cookies=cookies,
                    )

                # Detailed error reporting.
                if metadata_statuses:
                    status = metadata_statuses[-1]

                    if status in (401, 403):
                        raise ResolveError(
                            "DiskWala denied file access. [R13-403]"
                        )

                    if status in (404, 410):
                        raise ResolveError(
                            "DiskWala could not find this file. "
                            "[R13-404]"
                        )

                    if status == 429:
                        raise ResolveError(
                            "DiskWala is temporarily rate limiting "
                            "requests. [R13-429]"
                        )

                    if status >= 500:
                        raise ResolveError(
                            "DiskWala metadata service is unavailable. "
                            "[R13-500]"
                        )

                if stats["application_error"]:
                    raise ResolveError(
                        "DiskWala returned an unsuccessful file "
                        "response. Check file availability and "
                        "permissions. [R13-01]"
                    )

                if stats["invalid_json"] and not stats["parsed"]:
                    raise ResolveError(
                        "DiskWala returned unreadable file metadata. "
                        "[R13-02]"
                    )

                if stats["processing_errors"] and not candidates:
                    raise ResolveError(
                        "File metadata processing failed. [R13-03]"
                    )

                if stats["invalid_urls"]:
                    raise ResolveError(
                        "DiskWala returned a file URL that could "
                        "not be validated. [R13-04]"
                    )

                if stats["file_nodes"] and not stats["url_fields"]:
                    raise ResolveError(
                        "File information was received without "
                        "a recognized download URL. [R13-05]"
                    )

                if candidates:
                    raise ResolveError(
                        "The available file URLs returned HTTP "
                        "errors. [R13-06]"
                    )

                if stats["parsed"]:
                    raise ResolveError(
                        "DiskWala returned an unrecognized file "
                        "metadata structure. [R13-07]"
                    )

                raise ResolveError(
                    "DiskWala did not provide file metadata. "
                    "[R13-08]"
                )

            except PlaywrightTimeoutError as exc:
                raise ResolveError(
                    "DiskWala page loading timed out. [R13-09]"
                ) from exc

            except PlaywrightError as exc:
                log.warning(
                    "V13 BROWSER ERROR | type=%s",
                    type(exc).__name__,
                )

                raise ResolveError(
                    "The browser could not open DiskWala. "
                    "[R13-12]"
                ) from exc

            finally:
                # =============================================
                # V13.1 SAFE BROWSER CLEANUP
                # =============================================

                log.info("V13.1 BROWSER CLEANUP START")

                try:
                    page.remove_listener(
                        "response",
                        on_response,
                    )

                except KeyError:
                    # Listener was already removed during
                    # normal response processing.
                    pass

                except PlaywrightError as exc:
                    log.warning(
                        "V13.1 LISTENER CLEANUP | error=%s",
                        type(exc).__name__,
                    )

                # Cancel unfinished response processing.
                remaining = tuple(pending)

                for task in remaining:
                    if not task.done():
                        task.cancel()

                if remaining:
                    await asyncio.gather(
                        *remaining,
                        return_exceptions=True,
                    )

                pending.clear()

                # Close browser context.
                try:
                    await context.close()

                except PlaywrightError as exc:
                    log.warning(
                        "V13.1 CONTEXT CLEANUP | error=%s",
                        type(exc).__name__,
                    )

                # Close Chromium.
                try:
                    await browser.close()

                except PlaywrightError as exc:
                    log.warning(
                        "V13.1 BROWSER CLEANUP | error=%s",
                        type(exc).__name__,
                    )

                log.info("V13.1 BROWSER CLEANUP COMPLETE")

    async def resolve(self, share_url):
        if not self.validate_share_url(share_url):
            raise ResolveError(
                "Invalid DiskWala share URL."
            )

        item = await self.resolve_with_browser(
            share_url.strip()
        )

        if not isinstance(item, dict) or not item.get("url"):
            raise ResolveError(
                "DiskWala returned incomplete file information. "
                "[R13-13]"
            )

        return [item]


# ============================================================
# Public functions
# ============================================================

def source_of(url):
    if DiskwalaResolver.validate_share_url(url):
        return "diskwala"

    return None


async def resolve(url):
    timeout = _env_int(
        "DW_RESOLVE_TIMEOUT",
        75,
        15,
        120,
    )

    engine = DiskwalaResolver()

    try:
        async with asyncio.timeout(timeout):
            return await engine.resolve(url)

    except asyncio.CancelledError:
        raise

    except TimeoutError as exc:
        raise ResolveError(
            "DiskWala link resolution timed out. [R13-14]"
        ) from exc


# ============================================================
# URL refresh
# ============================================================

async def refresh_url(item):
    if not isinstance(item, dict):
        return None

    reference = item.get("ref") or {}

    if not isinstance(reference, dict):
        return None

    share_url = reference.get("share")

    if not DiskwalaResolver.validate_share_url(share_url):
        return None

    previous_url = item.get("url")

    log.info("V13 REFRESH START")

    timeout = _env_int(
        "DW_RESOLVE_TIMEOUT",
        75,
        15,
        120,
    )

    try:
        engine = DiskwalaResolver(
            previous_url=previous_url
        )

        async with asyncio.timeout(timeout):
            items = await engine.resolve(share_url)

        if not items:
            return None

        fresh = items[0]

        if not isinstance(fresh, dict):
            return None

        new_url = fresh.get("url")

        if not _valid_file_url(new_url, share_url):
            return None

        old_size = _positive_size(item.get("size"))
        new_size = _positive_size(fresh.get("size"))

        if old_size and new_size and old_size != new_size:
            log.warning(
                "V13 REFRESH REJECTED | size mismatch"
            )
            return None

        old_name = item.get("name")
        new_name = fresh.get("name")

        if (
            old_name
            and new_name
            and old_name != "diskwala_file"
            and new_name != "diskwala_file"
            and _safe_filename(old_name).casefold()
            != _safe_filename(new_name).casefold()
        ):
            log.warning(
                "V13 REFRESH REJECTED | filename mismatch"
            )
            return None

        updated = dict(item)

        updated["url"] = new_url
        updated["headers"] = dict(
            fresh.get("headers") or {}
        )

        updated["size"] = new_size or old_size

        updated["name"] = (
            old_name
            or new_name
            or "diskwala_file"
        )

        updated["media"] = (
            fresh.get("media")
            or item.get("media")
            or "document"
        )

        updated["content_type"] = (
            fresh.get("content_type")
            or item.get("content_type")
            or "application/octet-stream"
        )

        updated["source"] = "diskwala"
        updated["ref"] = dict(reference)

        log.info(
            "V13 REFRESH SUCCESS | changed=%s",
            previous_url != new_url,
        )

        return updated

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "V13 REFRESH FAILED | error=%s",
            type(exc).__name__,
        )

        return None



# ============================================================
# V18 download control detection (merged from download_controls.py)
# ============================================================
# DiskwalaV1 - V18 Download Control Detection
#
# Dynamic, conservative download control detection.
# Designed for asynchronous Playwright.
#
# Standalone helpers for asynchronous Playwright. Nothing above calls
# them yet; they are kept here so no code from the old
# handlers/download_controls.py is lost.

import time

try:
    from playwright.async_api import Error as PlaywrightError
except ImportError:  # playwright is imported lazily elsewhere in this file
    PlaywrightError = Exception


CONTROL_SELECTOR = """
button,
a[href],
[role="button"],
[role="link"],
input[type="button"],
input[type="submit"],
[onclick],
[tabindex="0"],
[aria-label],
[title],
[data-testid],
[download]
"""


CONTROL_INSPECT_JS = r"""
(element) => {
    const normalize = value => {
        return String(value || "")
            .replace(/\s+/g, " ")
            .trim()
            .toLowerCase();
    };

    const style = window.getComputedStyle(element);
    const rect = element.getBoundingClientRect();

    const visible =
        rect.width > 0 &&
        rect.height > 0 &&
        style.display !== "none" &&
        style.visibility !== "hidden" &&
        Number(style.opacity) !== 0;

    const disabled =
        element.matches(":disabled") ||
        element.hasAttribute("disabled") ||
        element.getAttribute("aria-disabled") === "true" ||
        element.closest("[inert]") !== null ||
        style.pointerEvents === "none";

    const text = normalize(
        element.innerText ||
        element.value ||
        ""
    );

    const aria = normalize(
        element.getAttribute("aria-label")
    );

    const title = normalize(
        element.getAttribute("title")
    );

    const testId = normalize(
        element.getAttribute("data-testid")
    );

    const tag = element.tagName.toLowerCase();

    const role = normalize(
        element.getAttribute("role")
    );

    const href = element.href || "";

    const interactive =
        tag === "button" ||
        tag === "input" ||
        (tag === "a" && !!href) ||
        role === "button" ||
        role === "link" ||
        typeof element.onclick === "function" ||
        (
            element.tabIndex === 0 &&
            style.cursor === "pointer"
        );

    const nestedControls = element.querySelectorAll(
        'button, a[href], [role="button"], input[type="submit"]'
    ).length;

    const nestedLabels = Array.from(
        element.querySelectorAll("span, strong, b, small")
    )
        .slice(0, 12)
        .map(node => normalize(node.innerText))
        .filter(value => value && value.length <= 80);

    return {
        tag,
        role,
        text: text.slice(0, 250),
        aria: aria.slice(0, 120),
        title: title.slice(0, 120),
        testId: testId.slice(0, 120),
        href,
        visible,
        disabled,
        interactive,
        nestedControls,
        nestedLabels,
        hasDownload: element.hasAttribute("download")
    };
}
"""


BLOCKED_LABEL = re.compile(
    r"\b("
    r"app|application|apk|install|android|ios|"
    r"play\s*store|google\s*play|app\s*store|"
    r"advertisement|sponsored|premium|upgrade|"
    r"subscribe|login|sign\s*in|register|"
    r"extension|software"
    r")\b",
    re.IGNORECASE,
)


DOWNLOAD_LABEL = re.compile(
    r"^(?:"
    r"download|"
    r"download file|"
    r"download this file|"
    r"download the file|"
    r"download now|"
    r"download original|"
    r"download original file|"
    r"free download|"
    r"direct download|"
    r"get file|"
    r"save file|"
    r"click here to download|"
    r"click here to download file|"
    r"click here to download this file|"
    r"click to download|"
    r"click to download file|"
    r"click to download this file"
    r")$",
    re.IGNORECASE,
)


SIZE_PATTERN = re.compile(
    r"\(?\s*\d+(?:\.\d+)?\s*"
    r"(?:bytes?|kb|mb|gb|tb|kib|mib|gib|tib)"
    r"\s*\)?",
    re.IGNORECASE,
)


def normalize_label(value):
    value = str(value or "").lower()

    value = SIZE_PATTERN.sub(" ", value)

    value = re.sub(
        r"[^a-z0-9\s]",
        " ",
        value,
    )

    return " ".join(value.split())


def permitted_destination(href, share_url):
    if not href:
        return True

    try:
        parsed = urlsplit(href)
        original = urlsplit(share_url)

        if parsed.scheme not in ("http", "https"):
            return False

        if parsed.username or parsed.password:
            return False

        host = (parsed.hostname or "").lower()
        source = (original.hostname or "").lower()

        if not host or not source:
            return False

        return host == source

    except (TypeError, ValueError):
        return False


def classify_control(info, share_url):
    if not info.get("visible"):
        return 0, "hidden"

    if info.get("disabled"):
        return 0, "disabled"

    if not info.get("interactive"):
        return 0, "not_interactive"

    if info.get("nestedControls", 0):
        return 0, "parent_container"

    labels = [
        info.get("text", ""),
        info.get("aria", ""),
        info.get("title", ""),
        info.get("testId", ""),
        *info.get("nestedLabels", []),
    ]

    labels = [
        normalize_label(label)
        for label in labels
        if label
    ]

    combined = " ".join(labels)

    if BLOCKED_LABEL.search(combined):
        return 0, "application_or_promotion"

    if not permitted_destination(
        info.get("href", ""),
        share_url,
    ):
        return 0, "external_destination"

    text = normalize_label(info.get("text"))

    if len(text) > 100:
        return 0, "oversized_label"

    if text and not DOWNLOAD_LABEL.fullmatch(text):
        return 0, "unknown_visible_label"

    if not any(
        DOWNLOAD_LABEL.fullmatch(label)
        for label in labels
    ):
        return 0, "unknown_label"

    score = 50

    if info.get("tag") == "button":
        score += 30

    if info.get("role") == "button":
        score += 20

    if info.get("hasDownload"):
        score += 25

    if "file" in text:
        score += 15

    if text == "download":
        score += 10

    return score, "accepted"


async def find_download_control(page, share_url):
    locator = page.locator(CONTROL_SELECTOR)

    try:
        count = min(await locator.count(), 150)

    except PlaywrightError:
        return None

    matches = []
    rejected = 0
    disabled = 0
    download_like = 0

    for index in range(count):
        element = locator.nth(index)

        try:
            info = await element.evaluate(
                CONTROL_INSPECT_JS,
                timeout=1200,
            )

        except PlaywrightError:
            continue

        raw_labels = " ".join([
            info.get("text", ""),
            info.get("aria", ""),
            info.get("title", ""),
            info.get("testId", ""),
            *info.get("nestedLabels", []),
        ]).lower()

        if not any(
            word in raw_labels
            for word in (
                "download",
                "get file",
                "save file",
            )
        ):
            continue

        download_like += 1

        score, reason = classify_control(
            info,
            share_url,
        )

        if reason == "disabled":
            disabled += 1

        elif score == 0:
            rejected += 1

        log.info(
            "V18 CONTROL | tag=%s "
            "interactive=%s status=%s "
            "reason=%s score=%d",
            info.get("tag"),
            info.get("interactive"),
            "accepted" if score else "rejected",
            reason,
            score,
        )

        if score > 0:
            matches.append(
                (score, element)
            )

    log.info(
        "V18 MATCH SUMMARY | "
        "scanned=%d download_like=%d "
        "accepted=%d disabled=%d rejected=%d",
        count,
        download_like,
        len(matches),
        disabled,
        rejected,
    )

    if not matches:
        return None

    matches.sort(
        key=lambda item: item[0],
        reverse=True,
    )

    return matches[0][1]


async def click_download_control(
    page,
    share_url,
    timeout=30,
    has_result=None,
):
    deadline = time.monotonic() + timeout
    scans = 0

    while time.monotonic() < deadline:
        if page.is_closed():
            return False

        if has_result and has_result():
            return False

        scans += 1

        try:
            remaining = deadline - time.monotonic()

            if remaining <= 0:
                break

            control = await asyncio.wait_for(
                find_download_control(
                    page,
                    share_url,
                ),
                timeout=remaining,
            )

            if control is None:
                await asyncio.sleep(1)
                continue

            if has_result and has_result():
                return False

            if not await control.is_visible():
                await asyncio.sleep(0.5)
                continue

            if not await control.is_enabled():
                await asyncio.sleep(0.5)
                continue

            # Validate again after possible DOM updates.
            info = await control.evaluate(
                CONTROL_INSPECT_JS,
                timeout=1500,
            )

            score, reason = classify_control(
                info,
                share_url,
            )

            if score <= 0:
                log.info(
                    "V18 REVALIDATION REJECTED | reason=%s",
                    reason,
                )
                await asyncio.sleep(0.5)
                continue

            log.info(
                "V18 DOWNLOAD CONTROL FOUND | "
                "tag=%s score=%d",
                info.get("tag"),
                score,
            )

            await control.click(
                timeout=3000,
            )

            log.info(
                "V18 DOWNLOAD CLICK SUCCESS | scans=%d",
                scans,
            )

            return True

        except asyncio.CancelledError:
            raise

        except asyncio.TimeoutError:
            break

        except PlaywrightError as exc:
            log.warning(
                "V18 CLICK ERROR | type=%s",
                type(exc).__name__,
            )

            await asyncio.sleep(0.75)

    log.warning(
        "V18 NO VERIFIED DOWNLOAD CONTROL | scans=%d",
        scans,
    )

    return False
