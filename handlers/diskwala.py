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

                    nodes = list(_file_nodes(payload))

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

            page.on("response", on_response)

            try:
                result = await page.goto(
                    share_url,
                    wait_until="domcontentloaded",
                    timeout=30_000,
                )

                if result is not None:
                    log.info(
                        "V13 SHARE PAGE | status=%d",
                        result.status,
                    )

                    if result.status in (404, 410):
                        raise ResolveError(
                            "The DiskWala share link is unavailable. "
                            "[R13-404]"
                        )

                    if result.status in (401, 403):
                        raise ResolveError(
                            "DiskWala denied access to this file. "
                            "[R13-403]"
                        )

                    if result.status == 429:
                        raise ResolveError(
                            "DiskWala is rate limiting requests. "
                            "Please try again later. [R13-429]"
                        )

                    if result.status >= 500:
                        raise ResolveError(
                            "DiskWala is temporarily unavailable. "
                            "[R13-500]"
                        )

                loop = asyncio.get_running_loop()
                deadline = loop.time() + wait_seconds

                ready = await wait_for_result(3)

                if not ready:
                    selectors = (
                        "button:has-text('Download')",
                        "a:has-text('Download')",
                        "button:has-text('Watch')",
                        "button:has-text('Play')",
                    )

                    for selector in selectors:
                        if has_result():
                            break

                        if loop.time() >= deadline:
                            break

                        if metadata_statuses and (
                            metadata_statuses[-1]
                            in (401, 403, 404, 410, 429)
                        ):
                            break

                        try:
                            element = page.locator(
                                selector
                            ).first

                            if not await element.is_visible():
                                continue

                            if not await element.is_enabled():
                                continue

                            log.info(
                                "V13 SHARE PAGE ACTION | "
                                "selector=%s",
                                selector,
                            )

                            await element.click(
                                timeout=2000,
                            )

                            remaining = max(
                                0,
                                deadline - loop.time(),
                            )

                            ready = await wait_for_result(
                                min(2, remaining)
                            )

                            if ready:
                                break

                        except PlaywrightError:
                            continue

                while loop.time() < deadline:
                    if has_result():
                        break

                    if (
                        metadata_statuses
                        and metadata_statuses[-1]
                        in (401, 403, 404, 410, 429)
                        and not pending
                    ):
                        break

                    await asyncio.sleep(0.25)

                if has_result():
                    await asyncio.sleep(0.75)

                # Stop accepting new browser responses before
                # collecting the final result.
                page.remove_listener(
                    "response",
                    on_response,
                )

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
