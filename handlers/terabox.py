"""
Terabox share-link resolver.

Public interface required by handlers/resolver.py:
    source_of(url)
    resolve(url)
    refresh_url(item)
    parse_cookie_text(raw)
    check_terabox_cookie(cookie)

The resolver uses only the ndus cookie stored in MongoDB.

It does not ask for:
    - username
    - password
    - additional cookies
    - jsToken
    - API tokens

The jsToken is extracted automatically from the public share page.

Returned item format:
    {
        "name": str,
        "size": int,
        "url": str,
        "headers": dict,
        "source": "terabox",
        "folder": str,
        "ref": {
            "share": str,
            "shorturl": str,
            "path": str,
            "fs_id": str,
        },
        "content_type": str,
        "media": "video" | "audio" | "photo" | "document",
    }
"""

import asyncio
import html
import json
import logging
import mimetypes
import os
import re

from urllib.parse import (
    parse_qs,
    unquote,
    urlencode,
    urljoin,
    urlsplit,
)

import aiohttp

from core import dbmain
from handlers.diskwala import ResolveError
from handlers import toolkits


log = logging.getLogger("terabox-resolver")


ENABLED = True


USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


APP_ID = "250528"


TERABOX_DOMAINS = (
    "terabox.com",
    "teraboxapp.com",
    "1024terabox.com",
    "1024tera.com",
    "terabox.app",
    "nephobox.com",
    "teraboxlink.com",
)


# Common public Terabox mirror domains seen in share links.
# Cookie values are never sent to hosts outside the trusted set below.
KNOWN_MIRROR_DOMAINS = (
    "4funbox.com",
    "mirrobox.com",
    "momerybox.com",
    "teraboxshare.com",
    "teraboxdownload.com",
)


TRUSTED_COOKIE_DOMAINS = frozenset(
    set(TERABOX_DOMAINS)
    | set(KNOWN_MIRROR_DOMAINS)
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
    ".ts",
)


AUDIO_EXTENSIONS = (
    ".mp3",
    ".m4a",
    ".aac",
    ".wav",
    ".flac",
    ".ogg",
    ".opus",
    ".wma",
)


IMAGE_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tiff",
    ".tif",
)


ARCHIVE_EXTENSIONS = (
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".iso",
)


MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_FOLDER_DEPTH = 32
MAX_FOLDER_ITEMS = 10000
MAX_REDIRECTS = 8


CONNECT_TIMEOUT = 30
READ_TIMEOUT = 90
TOTAL_TIMEOUT = 120


SESSION_LIMIT = 32


_NOT_AVAILABLE_TEXT = (
    "The Terabox file is unavailable, expired or requires "
    "a different share permission."
)


_COOKIE_ERROR_TEXT = (
    "The Terabox ndus cookie is missing, invalid or expired. "
    "Ask the admin to update it through /bsetting."
)


def _timeout():
    return aiohttp.ClientTimeout(
        total=TOTAL_TIMEOUT,
        connect=CONNECT_TIMEOUT,
        sock_connect=CONNECT_TIMEOUT,
        sock_read=READ_TIMEOUT,
    )


def _safe_host(url):
    try:
        return (
            urlsplit(str(url))
            .hostname
            or ""
        ).lower().rstrip(".")

    except (TypeError, ValueError):
        return ""


def _host_matches(host, domains):
    host = str(host or "").lower().rstrip(".")

    return any(
        host == domain
        or host.endswith("." + domain)
        for domain in domains
    )


def _looks_like_terabox_mirror(host):
    """
    Recognize likely Terabox mirrors for routing.

    This function only determines whether the link should be
    handled by this module. It does not authorize sending cookies.
    """

    host = str(host or "").lower().rstrip(".")

    if not host:
        return False

    if _host_matches(host, TRUSTED_COOKIE_DOMAINS):
        return True

    labels = host.split(".")

    if len(labels) < 2:
        return False

    registrable = ".".join(labels[-2:])

    if registrable in {
        "terabox.com",
        "teraboxapp.com",
        "1024terabox.com",
        "1024tera.com",
        "terabox.app",
        "nephobox.com",
        "teraboxlink.com",
    }:
        return True

    return bool(
        re.search(
            r"(?:^|[.-])"
            r"(?:tera|terabox|nephobox|4funbox|mirrobox|momerybox)"
            r"(?:[.-]|$)",
            host,
            flags=re.IGNORECASE,
        )
    )


def _cookie_allowed(host):
    """
    Return whether an ndus cookie may be sent to this host.

    Unknown domains are never allowed to receive the cookie.
    """

    return _host_matches(
        host,
        TRUSTED_COOKIE_DOMAINS,
    )


def _is_http_url(url):
    if not isinstance(url, str):
        return False

    url = url.strip()

    if not url or "\\" in url:
        return False

    if any(
        ord(char) < 32 or ord(char) == 127
        for char in url
    ):
        return False

    try:
        parsed = urlsplit(url)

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

    except (TypeError, ValueError):
        return False


def validate_share_url(url):
    """
    Validate a Terabox share URL.

    Supported patterns include:
        /s/<short-url>
        /sharing/link?surl=<short-url>
        /share/link?surl=<short-url>
        /share/<short-url>
    """

    if not ENABLED or not _is_http_url(url):
        return False

    try:
        parsed = urlsplit(url.strip())

    except (TypeError, ValueError):
        return False

    host = parsed.hostname or ""

    if not _looks_like_terabox_mirror(host):
        return False

    path = unquote(parsed.path or "").lower()

    query = parse_qs(
        parsed.query,
        keep_blank_values=True,
    )

    if query.get("surl"):
        return True

    if re.search(
        r"(?:^|/)(?:s|share|sharing|link|file)/"
        r"[A-Za-z0-9_-]{4,}",
        path,
    ):
        return True

    if re.search(
        r"(?:^|/)s/[A-Za-z0-9_-]{4,}",
        path,
    ):
        return True

    return False


def source_of(url):
    if validate_share_url(url):
        return "terabox"

    return None


def _clean_cookie_value(value):
    if value is None:
        return None

    value = str(value).strip()

    if not value:
        return None

    if any(
        character in value
        for character in ("\r", "\n", "\x00", ";")
    ):
        return None

    if any(character.isspace() for character in value):
        return None

    return value


def parse_cookie_text(raw):
    """
    Extract only the ndus cookie value.

    Accepted formats:
        raw ndus value
        ndus=VALUE
        Cookie: ndus=VALUE; ...
        ndus=VALUE; other=value
        Netscape cookies.txt

    The returned value never contains "ndus=".
    """

    if not isinstance(raw, str):
        return None

    text = raw.strip()

    if not text:
        return None

    # Netscape cookies.txt:
    # domain, include_subdomains, path, secure, expiry, name, value
    for line in text.splitlines():
        line = line.strip()

        if not line or line.startswith("#"):
            continue

        fields = line.split("\t")

        if len(fields) >= 7:
            name = fields[5].strip()

            if name == "ndus":
                value = fields[6].strip()

                cleaned = _clean_cookie_value(value)

                if cleaned:
                    return cleaned

    # Standard cookie/header format.
    match = re.search(
        r"(?:^|[;\s,])"
        r"ndus"
        r"\s*=\s*"
        r"([^;\s,\r\n]+)",
        text,
        flags=re.IGNORECASE,
    )

    if match:
        value = _clean_cookie_value(
            match.group(1)
        )

        if value:
            return value

    # JSON cookie exports.
    try:
        parsed = json.loads(text)

    except (TypeError, ValueError):
        parsed = None

    if parsed is not None:
        values = []

        if isinstance(parsed, dict):
            values.append(parsed.get("ndus"))

            cookies = parsed.get("cookies")

            if isinstance(cookies, list):
                for cookie in cookies:
                    if not isinstance(cookie, dict):
                        continue

                    if str(cookie.get("name", "")).lower() == "ndus":
                        values.append(cookie.get("value"))

            elif isinstance(cookies, dict):
                values.append(cookies.get("ndus"))

        elif isinstance(parsed, list):
            for cookie in parsed:
                if not isinstance(cookie, dict):
                    continue

                if str(cookie.get("name", "")).lower() == "ndus":
                    values.append(cookie.get("value"))

        for value in values:
            cleaned = _clean_cookie_value(value)

            if cleaned:
                return cleaned

    # Finally accept a plain raw value only if it does not look
    # like a complete cookie document.
    if (
        "=" not in text
        and "\t" not in text
        and len(text) >= 8
    ):
        return _clean_cookie_value(text)

    return None


def _cookie_header(ndus):
    value = _clean_cookie_value(ndus)

    if not value:
        return None

    return "ndus=" + value


def _base_headers(share_url=None, ndus=None):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": (
            "application/json, text/plain, */*"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
    }

    if share_url:
        parsed = urlsplit(share_url)

        headers["Referer"] = share_url

        if parsed.scheme and parsed.netloc:
            headers["Origin"] = (
                parsed.scheme
                + "://"
                + parsed.netloc
            )

    if ndus:
        host = _safe_host(
            share_url
            or "https://www.terabox.com/"
        )

        if _cookie_allowed(host):
            headers["Cookie"] = _cookie_header(ndus)

    return headers


def _extract_shorturl(url):
    parsed = urlsplit(url)

    query = parse_qs(
        parsed.query,
        keep_blank_values=True,
    )

    for key in (
        "surl",
        "shorturl",
        "shortUrl",
        "short_url",
    ):
        values = query.get(key)

        if values and values[0].strip():
            return values[0].strip()

    parts = [
        unquote(part)
        for part in parsed.path.split("/")
        if part
    ]

    for index, part in enumerate(parts):
        if part.lower() in {
            "s",
            "share",
            "sharing",
            "link",
            "file",
        }:
            if index + 1 < len(parts):
                candidate = parts[index + 1].strip()

                if re.fullmatch(
                    r"[A-Za-z0-9_-]{4,}",
                    candidate,
                ):
                    return candidate

    if parts:
        candidate = parts[-1].strip()

        if re.fullmatch(
            r"[A-Za-z0-9_-]{4,}",
            candidate,
        ):
            return candidate

    return None


def _extract_js_token(text):
    """
    Extract jsToken from common Terabox page formats.
    """

    if not isinstance(text, str):
        return None

    patterns = (
        r'window\.jsToken\s*=\s*["\']([^"\']+)',
        r'"jsToken"\s*:\s*"([^"]+)"',
        r"'jsToken'\s*:\s*'([^']+)'",
        r'jsToken.{0,80}?["\']([A-Za-z0-9_-]{16,})["\']',
        r'jsToken%22%3A%22([^"%]+)',
    )

    for pattern in patterns:
        match = re.search(
            pattern,
            text,
            flags=re.IGNORECASE,
        )

        if match:
            token = html.unescape(
                match.group(1).strip()
            )

            if token:
                return token

    return None


def _extract_page_shorturl(text):
    if not isinstance(text, str):
        return None

    patterns = (
        r'"shorturl"\s*:\s*"([^"]+)"',
        r'"surl"\s*:\s*"([^"]+)"',
        r'[?&]surl=([A-Za-z0-9_-]+)',
        r'/(?:s|share|sharing)/'
        r'([A-Za-z0-9_-]{4,})',
    )

    for pattern in patterns:
        match = re.search(
            pattern,
            text,
            flags=re.IGNORECASE,
        )

        if match:
            value = unquote(
                match.group(1).strip()
            )

            if value:
                return value

    return None


async def _read_response(response, maximum):
    content_length = response.headers.get(
        "Content-Length"
    )

    try:
        if content_length:
            if int(content_length) > maximum:
                raise ResolveError(
                    "Terabox returned an oversized metadata response."
                )

    except ValueError:
        pass

    data = bytearray()

    async for chunk in response.content.iter_chunked(
        256 * 1024
    ):
        data.extend(chunk)

        if len(data) > maximum:
            raise ResolveError(
                "Terabox returned an oversized metadata response."
            )

    return bytes(data)


async def _fetch_page(session, share_url, ndus):
    """
    Fetch the share page.

    The ndus cookie is sent only to a trusted Terabox
    domain. Unknown mirror hosts receive no cookie.
    """

    headers = _base_headers(
        share_url,
        ndus,
    )

    try:
        async with session.get(
            share_url,
            headers=headers,
            allow_redirects=True,
            max_redirects=MAX_REDIRECTS,
        ) as response:
            body = await _read_response(
                response,
                MAX_PAGE_BYTES,
            )

            final_url = str(response.url)

            if response.status in {
                401,
                403,
            }:
                raise ResolveError(
                    _COOKIE_ERROR_TEXT
                )

            if response.status >= 400:
                raise ResolveError(
                    "Terabox share page is unavailable."
                )

    except asyncio.CancelledError:
        raise

    except ResolveError:
        raise

    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        log.warning(
            "Terabox share page request failed: %s",
            type(exc).__name__,
        )

        raise ResolveError(
            "Terabox share page could not be opened."
        ) from exc

    try:
        text = body.decode(
            "utf-8",
            errors="replace",
        )

    except Exception as exc:
        raise ResolveError(
            "Terabox returned an unreadable share page."
        ) from exc

    return final_url, text


async def _json_get(
    session,
    url,
    params,
    ndus,
    share_url=None,
):
    headers = _base_headers(
        share_url or url,
        ndus,
    )

    headers["Accept"] = (
        "application/json, text/plain, */*"
    )

    try:
        async with session.get(
            url,
            params=params,
            headers=headers,
            allow_redirects=True,
            max_redirects=MAX_REDIRECTS,
        ) as response:
            body = await _read_response(
                response,
                MAX_JSON_BYTES,
            )

            if response.status in {
                401,
                403,
            }:
                raise ResolveError(
                    _COOKIE_ERROR_TEXT
                )

            if response.status == 429:
                raise ResolveError(
                    "Terabox is temporarily rate limiting requests. "
                    "Please try again later."
                )

            if response.status >= 400:
                raise ResolveError(
                    "Terabox metadata is unavailable."
                )

    except asyncio.CancelledError:
        raise

    except ResolveError:
        raise

    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        log.warning(
            "Terabox API request failed: %s",
            type(exc).__name__,
        )

        raise ResolveError(
            "Terabox metadata could not be loaded."
        ) from exc

    try:
        data = json.loads(
            body.decode(
                "utf-8",
                errors="replace",
            )
        )

    except (TypeError, ValueError) as exc:
        raise ResolveError(
            "Terabox returned invalid metadata."
        ) from exc

    if not isinstance(data, dict):
        raise ResolveError(
            "Terabox returned incomplete metadata."
        )

    return data


def _positive_int(value):
    if isinstance(value, bool):
        return 0

    if isinstance(value, int):
        return value if value > 0 else 0

    if isinstance(value, float):
        return int(value) if value > 0 else 0

    if isinstance(value, str):
        value = value.strip()

        if value.isdigit():
            return int(value)

    return 0


def _first_value(data, keys):
    if not isinstance(data, dict):
        return None

    for key in keys:
        value = data.get(key)

        if value is None:
            continue

        if isinstance(value, str):
            value = value.strip()

            if value:
                return value

        elif isinstance(value, (int, float)):
            return value

    return None


def _safe_filename(name):
    name = str(name or "terabox_file")

    name = re.sub(
        r'[\x00-\x1f\x7f<>:"/\\|?*]',
        "_",
        name,
    )

    name = name.strip(" .")

    if not name or name in {
        ".",
        "..",
    }:
        return "terabox_file"

    stem, extension = os.path.splitext(name)

    if len(extension) > 20:
        extension = ""

    return (
        stem[:220] + extension
    ) or "terabox_file"


def _filename(entry, direct_url=None):
    name = _first_value(
        entry,
        (
            "server_filename",
            "serverFilename",
            "filename",
            "file_name",
            "fileName",
            "name",
            "title",
        ),
    )

    if not name and direct_url:
        path_name = unquote(
            urlsplit(direct_url).path
        ).rsplit("/", 1)[-1]

        if path_name:
            name = path_name

    return _safe_filename(
        name or "terabox_file"
    )


def _content_type(entry, filename):
    value = _first_value(
        entry,
        (
            "mime_type",
            "mimeType",
            "content_type",
            "contentType",
            "mime",
        ),
    )

    if isinstance(value, str):
        value = value.split(
            ";",
            1,
        )[0].strip().lower()

        if "/" in value:
            return value

    guessed, _ = mimetypes.guess_type(
        filename
    )

    return guessed or "application/octet-stream"


def _media_type(filename, content_type):
    try:
        detected = toolkits.media_type(
            filename,
            content_type,
        )

        if detected:
            return detected

    except Exception:
        pass

    filename = filename.lower()
    content_type = str(
        content_type or ""
    ).lower()

    if content_type.startswith("video/"):
        return "video"

    if content_type.startswith("audio/"):
        return "audio"

    if content_type.startswith("image/"):
        return "photo"

    if filename.endswith(VIDEO_EXTENSIONS):
        return "video"

    if filename.endswith(AUDIO_EXTENSIONS):
        return "audio"

    if filename.endswith(IMAGE_EXTENSIONS):
        return "photo"

    return "document"


def _direct_url(entry):
    value = _first_value(
        entry,
        (
            "dlink",
            "dLink",
            "download_url",
            "downloadUrl",
            "download_link",
            "downloadLink",
            "direct_url",
            "directUrl",
            "url",
        ),
    )

    if not isinstance(value, str):
        return None

    value = html.unescape(
        value.strip()
    )

    if not _is_http_url(value):
        return None

    return value


def _file_id(entry):
    value = _first_value(
        entry,
        (
            "fs_id",
            "fsid",
            "fid",
            "file_id",
            "fileId",
            "id",
        ),
    )

    if value is None:
        return ""

    return str(value)


def _is_directory(entry):
    value = _first_value(
        entry,
        (
            "isdir",
            "is_dir",
            "isDirectory",
            "directory",
            "is_folder",
            "isFolder",
        ),
    )

    if isinstance(value, bool):
        return value

    return str(value or "").lower() in {
        "1",
        "true",
        "yes",
        "dir",
        "folder",
    }


def _entry_path(entry, fallback=""):
    value = _first_value(
        entry,
        (
            "path",
            "server_path",
            "serverPath",
            "dir",
        ),
    )

    if isinstance(value, str) and value.strip():
        return value.strip()

    return fallback


def _entry_size(entry):
    for key in (
        "size",
        "size_bytes",
        "sizeBytes",
        "file_size",
        "fileSize",
    ):
        value = _positive_int(
            entry.get(key)
            if isinstance(entry, dict)
            else None
        )

        if value:
            return value

    return 0


def _list_entries(data):
    """
    Find the list returned by the share/list API.
    """

    if not isinstance(data, dict):
        return []

    candidates = (
        data.get("list"),
        data.get("files"),
        data.get("items"),
        data.get("contents"),
    )

    for candidate in candidates:
        if isinstance(candidate, list):
            return [
                item
                for item in candidate
                if isinstance(item, dict)
            ]

    nested = data.get("data")

    if isinstance(nested, dict):
        return _list_entries(nested)

    return []


def _errno(data):
    if not isinstance(data, dict):
        return None

    value = data.get("errno")

    if value is None:
        value = data.get("error_code")

    if value is None:
        value = data.get("code")

    try:
        return int(value)

    except (TypeError, ValueError):
        return None


def _error_text(data):
    if not isinstance(data, dict):
        return ""

    for key in (
        "errmsg",
        "error",
        "message",
        "msg",
    ):
        value = data.get(key)

        if isinstance(value, str) and value.strip():
            return value.strip()

    nested = data.get("data")

    if isinstance(nested, dict):
        return _error_text(nested)

    return ""


def _check_api_response(data):
    code = _errno(data)

    if code in {
        2,
        3,
        4,
        5,
        6,
        31023,
        31024,
    }:
        message = _error_text(data)

        if code in {
            2,
            31023,
            31024,
        }:
            raise ResolveError(
                _COOKIE_ERROR_TEXT
            )

        raise ResolveError(
            message
            if message
            and len(message) < 180
            else _NOT_AVAILABLE_TEXT
        )

    if code not in (
        None,
        0,
    ):
        message = _error_text(data)

        raise ResolveError(
            message
            if message
            and len(message) < 180
            else "Terabox returned an unsuccessful response."
        )


async def _api_list(
    session,
    api_host,
    shorturl,
    js_token,
    ndus,
    share_url,
    directory=None,
):
    params = {
        "app_id": APP_ID,
        "jsToken": js_token or "",
        "shorturl": shorturl,
    }

    if directory:
        params["dir"] = directory

    else:
        params["root"] = "1"

    endpoint = (
        "https://"
        + api_host
        + "/share/list"
    )

    data = await _json_get(
        session,
        endpoint,
        params,
        ndus,
        share_url=share_url,
    )

    _check_api_response(data)

    return data


async def _resolve_dlink(
    session,
    value,
    share_url,
    ndus,
):
    """
    Follow a Terabox dlink when it redirects to a
    final download URL.

    The ndus cookie is attached only for a trusted
    Terabox host.
    """

    if not _is_http_url(value):
        return None

    host = _safe_host(value)

    headers = _base_headers(
        share_url,
        ndus if _cookie_allowed(host) else None,
    )

    try:
        async with session.get(
            value,
            headers=headers,
            allow_redirects=False,
        ) as response:
            location = response.headers.get(
                "Location"
            )

            if location:
                final = urljoin(
                    value,
                    location,
                )

                if _is_http_url(final):
                    return final

            content_type = str(
                response.headers.get(
                    "Content-Type",
                    "",
                )
            ).lower()

            if (
                response.status in {
                    200,
                    206,
                }
                and (
                    content_type.startswith(
                        (
                            "video/",
                            "audio/",
                            "image/",
                            "application/",
                        )
                    )
                    or content_type
                    == "application/octet-stream"
                )
            ):
                return value

            if response.status in {
                401,
                403,
            }:
                return value

            return value

    except asyncio.CancelledError:
        raise

    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
    ):
        return value


async def _download_link_for_entry(
    session,
    entry,
    share_url,
    ndus,
):
    direct = _direct_url(entry)

    if direct:
        return await _resolve_dlink(
            session,
            direct,
            share_url,
            ndus,
        )

    fs_id = _file_id(entry)

    if not fs_id:
        return None

    return None


def _make_item(
    share_url,
    shorturl,
    entry,
    direct_url,
    folder,
):
    if not direct_url:
        return None

    filename = _filename(
        entry,
        direct_url,
    )

    content_type = _content_type(
        entry,
        filename,
    )

    media = _media_type(
        filename,
        content_type,
    )

    path = _entry_path(
        entry,
        folder,
    )

    return {
        "name": filename,
        "size": _entry_size(entry),
        "url": direct_url,
        "headers": {
            "User-Agent": USER_AGENT,
            "Referer": share_url,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        },
        "source": "terabox",
        "folder": path,
        "ref": {
            "share": share_url,
            "shorturl": shorturl,
            "path": path,
            "fs_id": _file_id(entry),
        },
        "content_type": content_type,
        "media": media,
    }


async def _walk_folder(
    session,
    api_host,
    shorturl,
    js_token,
    ndus,
    share_url,
    directory=None,
    folder="",
    depth=0,
    counter=None,
):
    if depth > MAX_FOLDER_DEPTH:
        raise ResolveError(
            "Terabox folder nesting is too deep."
        )

    if counter is None:
        counter = [0]

    data = await _api_list(
        session,
        api_host,
        shorturl,
        js_token,
        ndus,
        share_url,
        directory=directory,
    )

    entries = _list_entries(data)

    if not entries:
        if depth == 0:
            raise ResolveError(
                _NOT_AVAILABLE_TEXT
            )

        return []

    results = []

    for entry in entries:
        counter[0] += 1

        if counter[0] > MAX_FOLDER_ITEMS:
            raise ResolveError(
                "The Terabox folder contains too many files."
            )

        name = _first_value(
            entry,
            (
                "server_filename",
                "serverFilename",
                "filename",
                "file_name",
                "fileName",
                "name",
            ),
        ) or "folder"

        child_path = _entry_path(
            entry,
            "",
        )

        if not child_path:
            if folder:
                child_path = (
                    folder.rstrip("/")
                    + "/"
                    + str(name)
                )

            else:
                child_path = str(name)

        if _is_directory(entry):
            nested = await _walk_folder(
                session,
                api_host,
                shorturl,
                js_token,
                ndus,
                share_url,
                directory=child_path,
                folder=child_path,
                depth=depth + 1,
                counter=counter,
            )

            results.extend(nested)

            continue

        direct = await _download_link_for_entry(
            session,
            entry,
            share_url,
            ndus,
        )

        if not direct:
            log.warning(
                "Terabox file has no usable dlink; skipped"
            )

            continue

        item = _make_item(
            share_url,
            shorturl,
            entry,
            direct,
            folder,
        )

        if item:
            results.append(item)

    return results


async def _build_session():
    connector = aiohttp.TCPConnector(
        limit=SESSION_LIMIT,
        limit_per_host=SESSION_LIMIT,
        ttl_dns_cache=300,
        enable_cleanup_closed=True,
        keepalive_timeout=30,
    )

    return aiohttp.ClientSession(
        connector=connector,
        timeout=_timeout(),
        headers={
            "User-Agent": USER_AGENT,
        },
        raise_for_status=False,
        trust_env=False,
    )


async def check_terabox_cookie(cookie):
    """
    Validate ndus against Terabox.

    Returns:
        (True, message)
        (False, message)
    """

    ndus = parse_cookie_text(
        cookie
    )

    if not ndus:
        return (
            False,
            "No valid ndus cookie was found.",
        )

    session = None

    try:
        session = await _build_session()

        endpoint = (
            "https://www.terabox.com"
            "/api/home/info"
        )

        data = await _json_get(
            session,
            endpoint,
            {
                "app_id": APP_ID,
            },
            ndus,
            share_url=(
                "https://www.terabox.com/"
            ),
        )

        code = _errno(data)

        if code not in (
            None,
            0,
        ):
            return (
                False,
                _COOKIE_ERROR_TEXT,
            )

        return (
            True,
            "Terabox ndus cookie is valid.",
        )

    except asyncio.CancelledError:
        raise

    except ResolveError as exc:
        message = str(exc)

        if (
            "cookie" in message.lower()
            or "ndus" in message.lower()
        ):
            return (
                False,
                _COOKIE_ERROR_TEXT,
            )

        return (
            False,
            "Terabox cookie validation failed.",
        )

    except Exception as exc:
        log.warning(
            "Terabox cookie check failed: %s",
            type(exc).__name__,
        )

        return (
            False,
            "Terabox cookie validation failed.",
        )

    finally:
        if session is not None:
            await session.close()


async def _get_saved_cookie():
    cookie = await dbmain.get_bot_setting(
        "terabox_cookie"
    )

    cookie = parse_cookie_text(
        cookie
    )

    if not cookie:
        raise ResolveError(
            _COOKIE_ERROR_TEXT
        )

    return cookie


async def resolve(url):
    """
    Resolve a Terabox share link into file items.

    Folder contents are returned in traversal order.
    """

    if not validate_share_url(url):
        raise ResolveError(
            "Invalid Terabox share URL."
        )

    share_url = str(url).strip()
    ndus = await _get_saved_cookie()

    shorturl = _extract_shorturl(
        share_url
    )

    if not shorturl:
        raise ResolveError(
            "Could not extract the Terabox share ID."
        )

    session = None

    try:
        session = await _build_session()

        final_page_url, page_text = await _fetch_page(
            session,
            share_url,
            ndus,
        )

        page_shorturl = _extract_page_shorturl(
            page_text
        )

        if page_shorturl:
            shorturl = page_shorturl

        js_token = _extract_js_token(
            page_text
        )

        if not js_token:
            # Some mirrors redirect to the canonical page.
            # Try the final page URL once more if it changed.
            if final_page_url != share_url:
                _, final_text = await _fetch_page(
                    session,
                    final_page_url,
                    ndus,
                )

                js_token = _extract_js_token(
                    final_text
                )

                page_shorturl = _extract_page_shorturl(
                    final_text
                )

                if page_shorturl:
                    shorturl = page_shorturl

        if not js_token:
            raise ResolveError(
                "Terabox did not provide the required page token."
            )

        api_host = "www.terabox.com"

        items = await _walk_folder(
            session,
            api_host,
            shorturl,
            js_token,
            ndus,
            share_url,
        )

        if not items:
            raise ResolveError(
                _NOT_AVAILABLE_TEXT
            )

        for item in items:
            item["ref"]["share"] = share_url
            item["ref"]["shorturl"] = shorturl

        return items

    except asyncio.CancelledError:
        raise

    except ResolveError:
        raise

    except Exception as exc:
        log.warning(
            "Terabox resolution failed: %s",
            type(exc).__name__,
        )

        raise ResolveError(
            "Terabox link resolution failed."
        ) from exc

    finally:
        if session is not None:
            await session.close()


async def refresh_url(item):
    """
    Refresh an expired Terabox direct URL.

    The original share link and file path are reused.
    The returned item keeps the original metadata where
    possible and replaces only the expired URL-related data.
    """

    if not isinstance(item, dict):
        return None

    reference = item.get("ref")

    if not isinstance(reference, dict):
        return None

    share_url = reference.get("share")

    if not validate_share_url(share_url):
        return None

    old_name = item.get("name")
    old_size = _positive_int(
        item.get("size")
    )

    try:
        fresh_items = await resolve(
            share_url
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Terabox URL refresh failed: %s",
            type(exc).__name__,
        )

        return None

    if not fresh_items:
        return None

    wanted_id = str(
        reference.get("fs_id")
        or ""
    )

    wanted_path = str(
        reference.get("path")
        or ""
    )

    selected = None

    for candidate in fresh_items:
        candidate_ref = candidate.get(
            "ref"
        ) or {}

        candidate_id = str(
            candidate_ref.get("fs_id")
            or ""
        )

        candidate_path = str(
            candidate_ref.get("path")
            or ""
        )

        if wanted_id and candidate_id == wanted_id:
            selected = candidate
            break

        if (
            wanted_path
            and candidate_path
            and candidate_path == wanted_path
        ):
            selected = candidate
            break

        if (
            old_name
            and candidate.get("name") == old_name
        ):
            selected = candidate

    if selected is None:
        if len(fresh_items) == 1:
            selected = fresh_items[0]

        else:
            return None

    new_size = _positive_int(
        selected.get("size")
    )

    if old_size and new_size and old_size != new_size:
        return None

    updated = dict(item)

    updated["url"] = selected.get(
        "url"
    )

    updated["headers"] = dict(
        selected.get("headers")
        or {}
    )

    updated["size"] = new_size or old_size

    updated["name"] = (
        old_name
        or selected.get("name")
        or "terabox_file"
    )

    updated["content_type"] = (
        selected.get("content_type")
        or item.get("content_type")
        or "application/octet-stream"
    )

    updated["media"] = (
        selected.get("media")
        or item.get("media")
        or "document"
    )

    updated["source"] = "terabox"

    selected_ref = selected.get(
        "ref"
    ) or {}

    merged_ref = dict(reference)
    merged_ref.update(selected_ref)
    merged_ref["share"] = share_url

    updated["ref"] = merged_ref

    if not updated.get("url"):
        return None

    return updated
