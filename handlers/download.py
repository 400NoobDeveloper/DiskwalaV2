# DISKWALA_HTTP_RECOVERY_V3

"""
DiskwalaV1 - Download Engine V6.1

Features:
- HTTP 204 and 205 empty-response recovery
- HTTP 400 and 404 URL recovery
- HTTP 401, 403 and 410 expiration handling
- HTTP 416 Range recovery
- HTTP 429 rate-limit handling
- HTTP 520-524 retry support
- Parallel downloading
- Single-connection fallback
- Interrupted download recovery
- Progress reporting
- Disk-space protection
- Public network address validation
- Safe redirect handling
- Bounded retry handling
- Empty file protection
"""

import asyncio
import errno
import inspect
import ipaddress
import logging
import mimetypes
import os
import re
import socket
import time

from contextlib import asynccontextmanager
from email.message import Message
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urljoin, urlsplit

import aiofiles
import aiohttp

from handlers import toolkits


# ============================================================
# Logging
# ============================================================

log = logging.getLogger("download")


# ============================================================
# Configuration
# ============================================================

VERSION = "6.1"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

SPEED_CONNECTIONS = {
    "normal": 1,
    "fast": 8,
    "max": 16,
}

MIB = 1024 ** 2

BLOCK_SIZE = MIB

MIN_SPLIT_SIZE = 8 * MIB
MIN_SEGMENT = 4 * MIB
MAX_SEGMENT = 32 * MIB

DISK_CHECK_EVERY = 32 * MIB

MAX_CONNECTIONS = 16
MAX_RETRIES = 5
MAX_REDIRECTS = 8

CONNECT_TIMEOUT = 30
READ_TIMEOUT = 90

EXPIRED_STATUSES = {
    401,
    403,
    410,
}

RETRY_STATUSES = {
    408,
    425,
    429,
    500,
    502,
    503,
    504,
    520,
    521,
    522,
    523,
    524,
}

LIMIT_STATUSES = {
    429,
    503,
}

REDIRECT_STATUSES = {
    301,
    302,
    303,
    307,
    308,
}

SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-api-key",
    "x-auth-token",
    "x-access-token",
    "referer",
    "origin",
}

HTML_TYPES = {
    "text/html",
    "application/xhtml+xml",
}


# ============================================================
# Exceptions
# ============================================================

class DownloadError(Exception):
    """Download error that can be displayed to the user."""


class LinkExpired(DownloadError):
    """The download URL may require refreshing."""


class NotAFile(DownloadError):
    """The server returned a web page instead of a file."""


class _NoRange(Exception):
    """The server rejected a Range request."""


class _BadRequest(DownloadError):
    """A normal GET returned HTTP 400."""


class _Blocked(Exception):

    def __init__(self, status):
        self.status = status
        super().__init__(f"HTTP {status}")


class _Retry(Exception):

    def __init__(self, reason, delay=None, status=0):
        self.delay = delay
        self.status = status
        super().__init__(reason)


# ============================================================
# General helpers
# ============================================================

def _safe_int(value, default=0):
    try:
        return max(0, int(value or 0))

    except (ValueError, TypeError, OverflowError):
        return default


def _safe_host(url):
    try:
        return urlsplit(str(url)).hostname or "unknown"

    except (ValueError, TypeError):
        return "unknown"


def _is_diskwala(item):
    if not isinstance(item, dict):
        return False

    reference = item.get("ref") or {}

    return (
        str(item.get("source") or "").lower()
        == "diskwala"
        and isinstance(reference, dict)
        and bool(reference.get("share"))
    )


# ============================================================
# Public IP address validation
# ============================================================

def _ip_is_public(host):
    try:
        value = str(host).strip().strip("[]")

        if "%" in value:
            return False

        address = ipaddress.ip_address(value)

        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped:
                address = address.ipv4_mapped

        return (
            address.is_global
            and not address.is_private
            and not address.is_loopback
            and not address.is_link_local
            and not address.is_multicast
            and not address.is_reserved
            and not address.is_unspecified
        )

    except (ValueError, TypeError):
        return False


class _PublicResolver(aiohttp.abc.AbstractResolver):

    def __init__(self):
        self.resolver = aiohttp.ThreadedResolver()

    async def resolve(
        self,
        host,
        port=0,
        family=socket.AF_INET,
    ):
        results = await self.resolver.resolve(
            host,
            port,
            family,
        )

        allowed = []

        for record in results:
            if _ip_is_public(record["host"]):
                allowed.append(record)

        if not allowed:
            raise OSError(
                errno.EACCES,
                "Private or restricted address blocked",
            )

        return allowed

    async def close(self):
        await self.resolver.close()


# ============================================================
# URL validation
# ============================================================

def _check_url(url):
    try:
        if not isinstance(url, str):
            raise DownloadError(
                "The download URL is missing."
            )

        if not url or url != url.strip():
            raise DownloadError(
                "Invalid download URL."
            )

        if any(
            ord(char) < 32 or ord(char) == 127
            for char in url
        ):
            raise DownloadError(
                "Invalid characters in the download URL."
            )

        if "\\" in url:
            raise DownloadError(
                "Invalid download URL."
            )

        parsed = urlsplit(url)

        if parsed.scheme.lower() not in {
            "http",
            "https",
        }:
            raise DownloadError(
                "Only HTTP and HTTPS links are supported."
            )

        host = parsed.hostname

        if not host:
            raise DownloadError(
                "The download server is missing."
            )

        if (
            parsed.username is not None
            or parsed.password is not None
        ):
            raise DownloadError(
                "URLs containing login details are not allowed."
            )

        port = parsed.port

        if port is not None and not 1 <= port <= 65535:
            raise DownloadError(
                "Invalid download server port."
            )

        normalized = host.lower().rstrip(".")

        if (
            normalized == "localhost"
            or normalized == "localhost.localdomain"
            or normalized.endswith(".localhost")
        ):
            raise DownloadError(
                "Local network addresses are blocked."
            )

        if "%" in host:
            raise DownloadError(
                "Invalid download server address."
            )

        if any(char.isspace() for char in host):
            raise DownloadError(
                "Invalid download server address."
            )

        try:
            ipaddress.ip_address(normalized)

        except ValueError:
            # Reject alternative numeric IP notations.
            try:
                socket.inet_aton(normalized)

            except (OSError, ValueError, UnicodeError):
                return

            raise DownloadError(
                "Nonstandard numeric addresses are blocked."
            )

        if not _ip_is_public(normalized):
            raise DownloadError(
                "Private network addresses are blocked."
            )

    except ValueError as exc:
        raise DownloadError(
            "Invalid download URL."
        ) from exc


def _origin(url):
    parsed = urlsplit(str(url))

    port = parsed.port

    if port is None:
        port = (
            443
            if parsed.scheme == "https"
            else 80
        )

    return (
        parsed.scheme.lower(),
        (parsed.hostname or "").lower(),
        port,
    )


# ============================================================
# Header handling
# ============================================================

def _strip_sensitive(headers):
    return {
        key: value
        for key, value in (headers or {}).items()
        if key.lower() not in SENSITIVE_HEADERS
    }


def _clean_headers(headers=None):
    result = {}

    blocked = {
        "range",
        "if-range",
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "accept-encoding",
        "proxy-authorization",
        "proxy-connection",
        "upgrade",
        "te",
        "trailer",
    }

    for key, value in (headers or {}).items():

        if value is None:
            continue

        key = str(key).strip()
        value = str(value).strip()

        if not key or not value:
            continue

        if key.lower() in blocked:
            continue

        if not re.fullmatch(
            r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+",
            key,
        ):
            continue

        if any(
            ord(char) < 32 or ord(char) == 127
            for char in value
        ):
            continue

        result[key] = value

    result["Accept-Encoding"] = "identity"

    return result


# ============================================================
# HTTP session
# ============================================================

def _session(limit=16):
    limit = max(1, int(limit))

    timeout = aiohttp.ClientTimeout(
        total=None,
        connect=CONNECT_TIMEOUT,
        sock_connect=CONNECT_TIMEOUT,
        sock_read=READ_TIMEOUT,
    )

    connector = aiohttp.TCPConnector(
        resolver=_PublicResolver(),
        ttl_dns_cache=300,
        limit=limit,
        limit_per_host=limit,
        enable_cleanup_closed=True,
    )

    return aiohttp.ClientSession(
        connector=connector,
        timeout=timeout,
        trust_env=False,
        auto_decompress=False,
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        },
    )


# ============================================================
# Safe HTTP requests and redirects
# ============================================================

@asynccontextmanager
async def _Open(
    session,
    method,
    url,
    headers=None,
    max_redirects=MAX_REDIRECTS,
):
    current = str(url)
    request_headers = dict(headers or {})

    for attempt in range(max_redirects + 1):

        _check_url(current)

        response = await session.request(
            method=method,
            url=current,
            headers=request_headers,
            allow_redirects=False,
        )

        try:
            location = response.headers.get(
                "Location"
            )

            if (
                response.status not in REDIRECT_STATUSES
                or not location
            ):
                yield response
                return

            if attempt >= max_redirects:
                raise DownloadError(
                    "The download URL redirected too many times."
                )

            try:
                next_url = urljoin(
                    str(response.url),
                    location,
                )

            except ValueError as exc:
                raise DownloadError(
                    "The server returned an invalid redirect."
                ) from exc

            _check_url(next_url)

            if _origin(current) != _origin(next_url):

                # Only forward ordinary download headers
                # across different origins.
                safe_names = {
                    "accept",
                    "accept-encoding",
                    "user-agent",
                    "range",
                    "if-range",
                }

                request_headers = {
                    key: value
                    for key, value in (
                        _strip_sensitive(
                            request_headers
                        ).items()
                    )
                    if key.lower() in safe_names
                }

            current = next_url

        finally:
            response.release()

    raise DownloadError(
        "Unable to follow the download redirect."
    )


# ============================================================
# Network errors
# ============================================================

def _net_error(exc):
    original = getattr(exc, "os_error", None)

    if getattr(original, "errno", None) == errno.EACCES:
        return DownloadError(
            "The download address is restricted."
        )

    if isinstance(exc, asyncio.TimeoutError):
        return DownloadError(
            "The download server timed out. "
            "Please try again."
        )

    if isinstance(
        exc,
        aiohttp.ClientConnectorCertificateError,
    ):
        return DownloadError(
            "The download server has an invalid "
            "SSL certificate."
        )

    if isinstance(exc, aiohttp.InvalidURL):
        return DownloadError(
            "The download URL is invalid."
        )

    if isinstance(exc, aiohttp.ClientConnectorError):
        return DownloadError(
            "Could not connect to the download server."
        )

    return DownloadError(
        f"Download connection failed "
        f"({type(exc).__name__})."
    )


def _expired_or_limited(status):
    if status in LIMIT_STATUSES:
        return DownloadError(
            f"The download server is temporarily busy "
            f"(HTTP {status}). Please try again later."
        )

    return LinkExpired(
        f"The download server rejected the file URL "
        f"(HTTP {status}). A fresh link is required."
    )


def _retry_after(response):
    value = response.headers.get(
        "Retry-After",
        "",
    ).strip()

    if not value:
        return None

    if value.isdigit():
        try:
            return int(value)
        except ValueError:
            return None

    try:
        date = parsedate_to_datetime(value)

        return max(
            0,
            int(date.timestamp() - time.time()) + 1,
        )

    except (
        ValueError,
        TypeError,
        OverflowError,
        OSError,
    ):
        return None


# ============================================================
# HTTP status handling - V6.1
# ============================================================

def _check_status(response, ranged=False):
    status = response.status

    host = getattr(
        getattr(response, "url", None),
        "host",
        "unknown",
    )

    # Successful file response.

    if status in (200, 206):
        return

    # HTTP 204 and 205 return no usable file data.

    if status in (204, 205):

        log.warning(
            "HTTP %d empty response | host=%s range=%s",
            status,
            host,
            ranged,
        )

        if ranged:
            log.warning(
                "Empty Range response. "
                "Switching to normal GET."
            )

            raise _NoRange()

        log.warning(
            "Normal GET returned HTTP %d. "
            "Requesting URL recovery.",
            status,
        )

        raise LinkExpired(
            f"The download server returned HTTP {status} "
            "without file data. A fresh download URL "
            "is required."
        )

    # Expired or restricted file URL.

    if status in EXPIRED_STATUSES:
        raise _Blocked(status)

    # Range request rejected.

    if ranged and status in (
        400,
        404,
        416,
        520,
    ):
        log.warning(
            "Range rejected | host=%s HTTP=%d",
            host,
            status,
        )

        raise _NoRange()

    # Normal GET rejected.

    if status == 400:
        raise _BadRequest(
            "The server rejected the download URL "
            "(HTTP 400)."
        )

    if status == 404:
        raise LinkExpired(
            "The download URL returned HTTP 404. "
            "A fresh download URL is required."
        )

    if status == 416:
        raise DownloadError(
            "The server rejected the requested file range."
        )

    if status == 431:
        raise DownloadError(
            "The download server rejected oversized "
            "request headers (HTTP 431)."
        )

    # Retry temporary upstream failures.

    if status in RETRY_STATUSES:
        log.warning(
            "Retryable upstream HTTP %d | host=%s",
            status,
            host,
        )

        raise _Retry(
            f"HTTP {status}",
            delay=_retry_after(response),
            status=status,
        )

    raise DownloadError(
        f"Download server returned HTTP {status}."
    )


# ============================================================
# Content validation
# ============================================================

def _check_content(response, check_html=True):
    content_type = (
        response.headers.get("Content-Type", "")
        .split(";", 1)[0]
        .strip()
        .lower()
    )

    if check_html and content_type in HTML_TYPES:
        raise NotAFile(
            "The server returned a web page "
            "instead of a downloadable file."
        )

    encoding = response.headers.get(
        "Content-Encoding",
        "",
    ).strip().lower()

    if encoding not in ("", "identity"):
        raise DownloadError(
            "The download server returned an "
            "unsupported encoded response."
        )

    return content_type


def _content_length(response):
    value = response.headers.get(
        "Content-Length"
    )

    if value is None:
        return None

    try:
        length = int(value)

        if length < 0:
            raise ValueError

        return length

    except (ValueError, TypeError) as exc:
        raise DownloadError(
            "The server returned an invalid file size."
        ) from exc


def _parse_range(response):
    value = response.headers.get(
        "Content-Range",
        "",
    ).strip()

    match = re.fullmatch(
        r"bytes\s+(\d+)-(\d+)/(\d+)",
        value,
        re.IGNORECASE,
    )

    if not match:
        return None

    try:
        start, end, total = map(
            int,
            match.groups(),
        )

    except ValueError:
        return None

    if (
        total <= 0
        or start < 0
        or end < start
        or end >= total
    ):
        return None

    length = _content_length(response)

    if (
        length is not None
        and length != end - start + 1
    ):
        return None

    return start, end, total


# ============================================================
# Retry management
# ============================================================

def _backoff(attempt, delay=None):
    if delay is not None:
        return max(1, int(delay))

    return min(
        30,
        2 ** max(0, attempt - 1),
    )


async def _wait_retry(exc, attempt):
    status = getattr(exc, "status", 0)

    if isinstance(
        exc,
        (
            aiohttp.InvalidURL,
            aiohttp.ClientConnectorCertificateError,
        ),
    ):
        raise _net_error(exc) from exc

    original = getattr(exc, "os_error", None)

    if getattr(original, "errno", None) == errno.EACCES:
        raise _net_error(exc) from exc

    if attempt >= MAX_RETRIES:

        if status in LIMIT_STATUSES:
            raise _Blocked(status) from exc

        if status:
            raise DownloadError(
                f"The download server returned HTTP "
                f"{status} after {MAX_RETRIES} attempts."
            ) from exc

        if isinstance(exc, _Retry):
            raise DownloadError(
                "The download failed after multiple attempts."
            ) from exc

        raise _net_error(exc) from exc

    delay = _backoff(
        attempt,
        getattr(exc, "delay", None),
    )

    if delay > 120:
        raise DownloadError(
            "The download server requested a long wait. "
            "Please try again later."
        ) from exc

    log.warning(
        "Download retry %d/%d | status=%s "
        "error=%s delay=%ds",
        attempt,
        MAX_RETRIES,
        status or "-",
        type(exc).__name__,
        delay,
    )

    await asyncio.sleep(delay)


# ============================================================
# Filename detection
# ============================================================

def filename_from_headers(
    headers,
    url,
    content_type="",
):
    filename = ""

    disposition = headers.get(
        "Content-Disposition",
        "",
    )

    if disposition:
        try:
            message = Message()

            message["Content-Disposition"] = disposition

            filename = message.get_filename() or ""

        except (
            ValueError,
            TypeError,
            LookupError,
        ):
            filename = ""

    if not filename:
        path = urlsplit(str(url)).path

        filename = unquote(
            os.path.basename(path)
        )

    filename = str(filename).replace(
        "\\",
        "/",
    )

    filename = os.path.basename(filename)

    filename = toolkits.clean_filename(
        filename,
        "file",
    )

    if (
        not os.path.splitext(filename)[1]
        and content_type
    ):
        extension = mimetypes.guess_extension(
            content_type,
            strict=False,
        )

        if extension == ".jpe":
            extension = ".jpg"

        if extension:
            filename += extension

    return filename


# ============================================================
# Download progress
# ============================================================

class _State:

    def __init__(self, total, progress):
        self.total = _safe_int(total)
        self.done = 0
        self.progress = progress
        self.last_report = 0.0
        self.lock = asyncio.Lock()
        self.etag = None

    def reset(self):
        self.done = 0
        self.last_report = 0.0

    async def add(self, count):
        self.done += count

        if self.progress is None:
            return

        now = asyncio.get_running_loop().time()

        if now - self.last_report >= 0.5:
            self.last_report = now

            await self.report()

    async def report(self):
        if self.progress is None:
            return

        async with self.lock:
            try:
                result = self.progress(
                    self.done,
                    self.total,
                )

                if inspect.isawaitable(result):
                    await result

            except asyncio.CancelledError:
                raise

            except Exception as exc:
                log.debug(
                    "Progress reporting failed: %s",
                    type(exc).__name__,
                )


# ============================================================
# Download probe
# ============================================================

async def probe(
    session,
    url,
    headers=None,
    check_html=True,
    use_range=True,
):
    base_headers = _clean_headers(headers)

    ranged = bool(use_range)

    attempts = 0

    while True:

        request_headers = base_headers.copy()

        if ranged:
            request_headers["Range"] = "bytes=0-0"

        try:
            async with _Open(
                session,
                "GET",
                url,
                request_headers,
            ) as response:

                log.info(
                    "Download probe | host=%s "
                    "status=%d range=%s",
                    response.url.host,
                    response.status,
                    ranged,
                )

                _check_status(
                    response,
                    ranged=ranged,
                )

                content_type = _check_content(
                    response,
                    check_html=check_html,
                )

                supports_ranges = False
                size = 0

                if response.status == 206:

                    parsed = _parse_range(response)

                    if not parsed:
                        if ranged:
                            raise _NoRange()

                        raise DownloadError(
                            "Invalid partial file response."
                        )

                    start, end, total = parsed

                    if start != 0:
                        if ranged:
                            raise _NoRange()

                        raise DownloadError(
                            "Invalid starting file position."
                        )

                    if ranged and end != 0:
                        raise _NoRange()

                    if not ranged and end != total - 1:
                        raise DownloadError(
                            "The server returned only part "
                            "of the file."
                        )

                    size = total
                    supports_ranges = ranged

                else:
                    length = _content_length(
                        response
                    )

                    if length == 0:
                        if ranged:
                            raise _NoRange()

                        raise DownloadError(
                            "The requested file is empty."
                        )

                    size = length or 0

                name = filename_from_headers(
                    response.headers,
                    response.url,
                    content_type,
                )

                etag = response.headers.get(
                    "ETag",
                    "",
                ).strip()

                # Weak entity tags cannot safely validate
                # parallel segments or resumed downloads.

                if (
                    not etag.startswith('"')
                    or not etag.endswith('"')
                ):
                    etag = None

                return {
                    "url": str(response.url),
                    "size": size,
                    "ranges": supports_ranges,
                    "content_type": content_type,
                    "name": name,
                    "etag": etag,
                }

        except _NoRange:
            if not ranged:
                raise DownloadError(
                    "The server returned an invalid file response."
                )

            log.warning(
                "Range probe rejected. "
                "Retrying with normal GET."
            )

            ranged = False
            attempts = 0

            continue

        except _Blocked as exc:
            raise _expired_or_limited(
                exc.status
            ) from exc

        except asyncio.CancelledError:
            raise

        except DownloadError:
            raise

        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            _Retry,
        ) as exc:

            attempts += 1

            try:
                await _wait_retry(
                    exc,
                    attempts,
                )

            except _Blocked as blocked:
                raise _expired_or_limited(
                    blocked.status
                ) from blocked


# ============================================================
# Direct file link support
# ============================================================

async def probe_item(url):
    _check_url(url)

    try:
        async with _session(limit=2) as session:

            details = await probe(
                session,
                url,
                headers={},
                check_html=True,
            )

    except LinkExpired as exc:
        raise DownloadError(
            "The direct download URL did not return "
            "a usable file. Please send a working link."
        ) from exc

    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
    ) as exc:
        raise _net_error(exc) from exc

    name = details["name"]

    content_type = details["content_type"]

    return {
        "name": name,
        "size": details["size"],
        "url": url,
        "headers": {},
        "source": "direct",
        "folder": "",
        "ref": {},
        "content_type": content_type,
        "media": toolkits.media_type(
            name,
            content_type,
        ),
    }


# ============================================================
# Disk-space protection
# ============================================================

def _check_disk(size=0):
    if size and not toolkits.disk_fits(size):
        raise DownloadError(
            "The server does not have enough "
            "free disk space."
        )

    if toolkits.free_disk() < toolkits.DISK_MARGIN:
        raise DownloadError(
            "The server is running out of disk space."
        )


# ============================================================
# Segment download
# ============================================================

async def _get_range(
    session,
    url,
    headers,
    fh,
    start,
    end,
    state,
):
    position = start

    attempts = 0

    while position <= end:

        request_headers = _clean_headers(
            headers
        )

        request_headers["Range"] = (
            f"bytes={position}-{end}"
        )

        if state.etag:
            request_headers["If-Range"] = state.etag

        try:
            async with _Open(
                session,
                "GET",
                url,
                request_headers,
            ) as response:

                _check_status(
                    response,
                    ranged=True,
                )

                if response.status != 206:
                    raise _NoRange()

                _check_content(response)

                parsed = _parse_range(response)

                if not parsed:
                    raise _NoRange()

                actual_start, actual_end, total = parsed

                if actual_start != position:
                    raise _NoRange()

                if actual_end != end:
                    raise _NoRange()

                if total != state.total:
                    raise DownloadError(
                        "The file size changed during downloading."
                    )

                response_etag = response.headers.get(
                    "ETag"
                )

                if (
                    state.etag
                    and response_etag
                    and response_etag != state.etag
                ):
                    raise DownloadError(
                        "The file changed during downloading."
                    )

                await fh.seek(position)

                async for block in (
                    response.content.iter_chunked(
                        BLOCK_SIZE
                    )
                ):

                    if not block:
                        continue

                    remaining = end - position + 1

                    if len(block) > remaining:
                        raise _NoRange()

                    written = await fh.write(
                        block
                    )

                    if written != len(block):
                        raise DownloadError(
                            "Could not save the complete "
                            "download segment."
                        )

                    position += written

                    await state.add(written)

                if position <= end:
                    raise _Retry(
                        "The segment connection ended early."
                    )

                return

        except asyncio.CancelledError:
            raise

        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            _Retry,
        ) as exc:

            attempts += 1

            await _wait_retry(
                exc,
                attempts,
            )


# ============================================================
# Parallel download manager
# ============================================================

async def _segmented(
    session,
    url,
    headers,
    dest,
    size,
    connections,
    state,
):
    segment_size = size // max(
        1,
        connections * 2,
    )

    segment_size = min(
        MAX_SEGMENT,
        max(
            MIN_SEGMENT,
            segment_size,
        ),
    )

    boundaries = iter(
        range(
            0,
            size,
            segment_size,
        )
    )

    _check_disk(size)

    async with aiofiles.open(
        dest,
        "wb",
    ) as output:

        await output.truncate(size)

    async def worker():

        async with aiofiles.open(
            dest,
            "r+b",
        ) as output:

            while True:

                offset = next(
                    boundaries,
                    None,
                )

                if offset is None:
                    return

                _check_disk()

                last_byte = min(
                    offset + segment_size,
                    size,
                ) - 1

                await _get_range(
                    session,
                    url,
                    headers,
                    output,
                    offset,
                    last_byte,
                    state,
                )

    segment_count = (
        size + segment_size - 1
    ) // segment_size

    worker_count = min(
        connections,
        segment_count,
    )

    log.info(
        "Parallel download | connections=%d "
        "size=%d segment_size=%d",
        worker_count,
        size,
        segment_size,
    )

    tasks = [
        asyncio.create_task(worker())
        for _ in range(worker_count)
    ]

    try:
        await asyncio.gather(*tasks)

    finally:
        for task in tasks:
            if not task.done():
                task.cancel()

        await asyncio.gather(
            *tasks,
            return_exceptions=True,
        )

    if state.done != size:
        raise DownloadError(
            "One or more download segments are incomplete."
        )


# ============================================================
# Single-connection download
# ============================================================

async def _single(
    session,
    url,
    headers,
    dest,
    size,
    ranges,
    state,
):
    position = 0
    attempts = 0
    disk_checked = 0

    expected = _safe_int(size)

    base_headers = _clean_headers(
        headers
    )

    if expected:
        state.total = expected

    async with aiofiles.open(
        dest,
        "wb",
    ) as output:

        async def restart():
            nonlocal position, disk_checked

            await output.seek(0)
            await output.truncate(0)

            position = 0
            disk_checked = 0

            state.reset()

        while True:

            if position and (
                not ranges or not state.etag
            ):
                await restart()

            resuming = bool(
                position
                and ranges
                and state.etag
            )

            request_headers = base_headers.copy()

            if resuming:
                request_headers["Range"] = (
                    f"bytes={position}-"
                )

                request_headers["If-Range"] = (
                    state.etag
                )

            try:
                async with _Open(
                    session,
                    "GET",
                    url,
                    request_headers,
                ) as response:

                    log.info(
                        "Single download | "
                        "host=%s status=%d resume=%s",
                        response.url.host,
                        response.status,
                        resuming,
                    )

                    _check_status(
                        response,
                        ranged=resuming,
                    )

                    _check_content(response)

                    response_etag = response.headers.get(
                        "ETag",
                        "",
                    ).strip()

                    if (
                        resuming
                        and response_etag
                        and response_etag != state.etag
                    ):
                        raise _NoRange()

                    if response.status == 206:

                        parsed = _parse_range(
                            response
                        )

                        if not parsed:
                            if resuming:
                                raise _NoRange()

                            raise DownloadError(
                                "The server returned an "
                                "invalid partial file."
                            )

                        start, end, total = parsed

                        if (
                            start != position
                            or end != total - 1
                        ):
                            if resuming:
                                raise _NoRange()

                            raise DownloadError(
                                "The server returned an "
                                "incomplete file range."
                            )

                        if expected and total != expected:
                            raise DownloadError(
                                "The file size changed "
                                "during downloading."
                            )

                        if not expected:
                            _check_disk(total)

                            expected = total
                            state.total = total

                    else:

                        if resuming:
                            log.warning(
                                "Resume ignored. "
                                "Restarting from the beginning."
                            )

                            ranges = False

                            await restart()

                        length = _content_length(
                            response
                        )

                        if length == 0:
                            raise DownloadError(
                                "The download server returned "
                                "an empty file."
                            )

                        if (
                            expected
                            and length is not None
                            and length != expected
                        ):
                            raise DownloadError(
                                "The downloaded file size "
                                "does not match the expected size."
                            )

                        if not expected and length:
                            _check_disk(length)

                            expected = length
                            state.total = length

                    if position == 0:
                        if (
                            response_etag.startswith('"')
                            and response_etag.endswith('"')
                        ):
                            state.etag = response_etag
                        else:
                            state.etag = None

                    async for block in (
                        response.content.iter_chunked(
                            BLOCK_SIZE
                        )
                    ):
                        if not block:
                            continue

                        if (
                            expected
                            and position + len(block) > expected
                        ):
                            raise DownloadError(
                                "The server sent more bytes "
                                "than expected."
                            )

                        if (
                            position == 0
                            or position - disk_checked
                            >= DISK_CHECK_EVERY
                        ):
                            _check_disk()

                            disk_checked = position

                        written = await output.write(
                            block
                        )

                        if written != len(block):
                            raise DownloadError(
                                "Could not save the complete file."
                            )

                        position += written

                        await state.add(written)

                if expected and position < expected:
                    raise _Retry(
                        "The download connection ended early."
                    )

                if position <= 0:
                    raise DownloadError(
                        "No file data was received."
                    )

                await output.flush()

                log.info(
                    "Single download completed | bytes=%d",
                    position,
                )

                return

            except _NoRange:
                if not resuming:
                    raise DownloadError(
                        "The server rejected the file response."
                    )

                log.warning(
                    "Resume Range rejected. "
                    "Restarting without Range."
                )

                ranges = False

                await restart()

                continue

            except asyncio.CancelledError:
                raise

            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                _Retry,
            ) as exc:

                attempts += 1

                await _wait_retry(
                    exc,
                    attempts,
                )


# ============================================================
# Connection fallback
# ============================================================

def _levels(connections):
    current = max(
        1,
        min(
            _safe_int(connections, 1),
            MAX_CONNECTIONS,
        ),
    )

    result = []

    while current > 1:

        result.append(current)

        if current <= 4:
            break

        current = max(
            1,
            current // 2,
        )

    result.append(1)

    return result


# ============================================================
# Final file verification
# ============================================================

async def _verify_download(
    dest,
    expected,
    state,
):
    if not os.path.isfile(dest):
        raise DownloadError(
            "The downloaded file was not created."
        )

    written = os.path.getsize(dest)

    if written <= 0:
        raise DownloadError(
            "The downloaded file is empty."
        )

    if expected and written != expected:
        raise DownloadError(
            "Incomplete download: "
            f"{toolkits.human_size(written)} of "
            f"{toolkits.human_size(expected)}."
        )

    if written != state.done:
        raise DownloadError(
            "The downloaded byte count does not match "
            "the saved file."
        )

    state.total = written
    state.done = written

    await state.report()

    log.info(
        "Download verification passed | bytes=%d",
        written,
    )

    return written


# ============================================================
# Main download function
# ============================================================

async def fetch(
    item,
    dest,
    connections=8,
    progress=None,
):
    """
    Download a file to the destination path.

    Returns:
        Number of successfully downloaded bytes.

    Raises:
        DownloadError
        LinkExpired
        NotAFile
        asyncio.CancelledError
    """

    if not isinstance(item, dict):
        raise DownloadError(
            "Invalid download information."
        )

    url = item.get("url")

    if not url:
        raise DownloadError(
            "The download URL is missing."
        )

    _check_url(url)

    is_diskwala = _is_diskwala(item)

    source = str(
        item.get("source") or "direct"
    ).lower()

    headers = _clean_headers(
        item.get("headers") or {}
    )

    connections = max(
        1,
        min(
            _safe_int(connections, 1),
            MAX_CONNECTIONS,
        ),
    )

    metadata_size = _safe_int(
        item.get("size")
    )

    state = _State(
        metadata_size,
        progress,
    )

    log.info(
        "Download Engine V%s | "
        "source=%s host=%s connections=%d",
        VERSION,
        source,
        _safe_host(url),
        connections,
    )

    try:
        _check_disk(metadata_size)

        async with _session(
            limit=connections + 2
        ) as session:

            # ------------------------------------------------
            # Avoid an unnecessary probe for normal-speed
            # DiskWala downloads.
            # ------------------------------------------------

            if is_diskwala and connections == 1:

                log.info(
                    "DiskWala direct GET enabled. "
                    "Skipping separate download probe."
                )

                await _single(
                    session,
                    url,
                    headers,
                    dest,
                    metadata_size,
                    False,
                    state,
                )

                return await _verify_download(
                    dest,
                    state.total or metadata_size,
                    state,
                )

            # ------------------------------------------------
            # Probe for parallel download support.
            # ------------------------------------------------

            try:
                info = await probe(
                    session,
                    url,
                    headers=headers,
                    check_html=True,
                    use_range=True,
                )

            except LinkExpired:
                log.warning(
                    "Download probe did not return a usable "
                    "file URL | source=%s",
                    source,
                )

                raise

            size = _safe_int(
                info.get("size")
            )

            if not size:
                size = metadata_size

            if (
                metadata_size
                and size
                and metadata_size != size
            ):
                raise DownloadError(
                    "The resolved file size does not "
                    "match the download server."
                )

            supports_ranges = bool(
                info.get("ranges")
            )

            state.total = size

            state.etag = info.get("etag")

            _check_disk(size)

            log.info(
                "File information | "
                "size=%d ranges=%s strong_etag=%s",
                size,
                supports_ranges,
                bool(state.etag),
            )

            # Only combine concurrent segments when the
            # server provides a strong entity validator.

            if (
                supports_ranges
                and state.etag
                and connections > 1
                and size >= MIN_SPLIT_SIZE
            ):
                levels = _levels(
                    connections
                )

            else:
                levels = [1]

            # ------------------------------------------------
            # Download using available connection levels.
            # ------------------------------------------------

            for count in levels:

                if count > 1 and not supports_ranges:
                    continue

                state.reset()

                try:
                    if count > 1:

                        await _segmented(
                            session,
                            url,
                            headers,
                            dest,
                            size,
                            count,
                            state,
                        )

                    else:
                        await _single(
                            session,
                            url,
                            headers,
                            dest,
                            size,
                            supports_ranges,
                            state,
                        )

                    break

                except _NoRange:

                    if count == 1:
                        raise DownloadError(
                            "The server refused the download."
                        )

                    log.warning(
                        "Parallel Range download rejected. "
                        "Switching to normal GET."
                    )

                    toolkits.remove_file(dest)

                    supports_ranges = False

                    state.reset()

                    continue

                except _Blocked as exc:

                    if (
                        count == 1
                        or exc.status in LIMIT_STATUSES
                    ):
                        raise _expired_or_limited(
                            exc.status
                        ) from exc

                    log.warning(
                        "HTTP %d with %d connections. "
                        "Trying fewer connections.",
                        exc.status,
                        count,
                    )

                    toolkits.remove_file(dest)

                    state.reset()

                    continue

            else:
                raise DownloadError(
                    "All available download methods failed."
                )

        # ----------------------------------------------------
        # Verify the saved file.
        # ----------------------------------------------------

        return await _verify_download(
            dest,
            state.total or size,
            state,
        )

    except asyncio.CancelledError:

        log.info(
            "Download cancelled."
        )

        toolkits.remove_file(dest)

        raise

    except _BadRequest as exc:

        toolkits.remove_file(dest)

        if is_diskwala:
            raise LinkExpired(
                "DiskWala rejected the download URL "
                "(HTTP 400). A fresh link is required."
            ) from exc

        raise DownloadError(
            str(exc)
        ) from exc

    except _Blocked as exc:

        toolkits.remove_file(dest)

        error = _expired_or_limited(
            exc.status
        )

        if not is_diskwala:
            raise DownloadError(
                str(error)
            ) from exc

        raise error from exc

    except LinkExpired as exc:

        toolkits.remove_file(dest)

        if is_diskwala:
            log.warning(
                "DiskWala URL recovery requested | host=%s",
                _safe_host(url),
            )

            raise

        raise DownloadError(
            "The direct download URL did not return "
            "a usable file. Please provide a working link."
        ) from exc

    except _Retry as exc:

        toolkits.remove_file(dest)

        raise DownloadError(
            "The download server is temporarily unavailable."
        ) from exc

    except DownloadError:

        toolkits.remove_file(dest)

        raise

    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
    ) as exc:

        toolkits.remove_file(dest)

        raise _net_error(exc) from exc

    except OSError as exc:

        toolkits.remove_file(dest)

        if exc.errno == errno.ENOSPC:
            raise DownloadError(
                "The server disk is full."
            ) from exc

        if exc.errno == errno.EACCES:
            raise DownloadError(
                "The download destination or address "
                "is not accessible."
            ) from exc

        raise DownloadError(
            f"File operation failed "
            f"({type(exc).__name__})."
        ) from exc


# ============================================================
# Local HTTP status self-tests
# ============================================================

def _run_self_tests():
    from types import SimpleNamespace

    def response(status):
        return SimpleNamespace(
            status=status,
            headers={},
            url=SimpleNamespace(
                host="test.invalid"
            ),
        )

    def expect_error(
        status,
        ranged,
        expected_error,
    ):
        try:
            _check_status(
                response(status),
                ranged=ranged,
            )

        except expected_error:
            print(
                f"PASS: HTTP {status} "
                f"range={ranged} -> "
                f"{expected_error.__name__}"
            )

            return

        raise RuntimeError(
            f"HTTP {status} recovery test failed."
        )

    print("=" * 60)
    print("DiskwalaV1 Download Engine V6.1")
    print("Running local HTTP recovery tests")
    print("=" * 60)

    for status in (200, 206):
        _check_status(
            response(status)
        )

        print(
            f"PASS: HTTP {status} accepted."
        )

    for status in (204, 205):

        expect_error(
            status,
            True,
            _NoRange,
        )

        expect_error(
            status,
            False,
            LinkExpired,
        )

    expect_error(
        400,
        True,
        _NoRange,
    )

    expect_error(
        400,
        False,
        _BadRequest,
    )

    expect_error(
        404,
        True,
        _NoRange,
    )

    expect_error(
        404,
        False,
        LinkExpired,
    )

    expect_error(
        416,
        True,
        _NoRange,
    )

    expect_error(
        431,
        False,
        DownloadError,
    )

    for status in (401, 403, 410):
        expect_error(
            status,
            False,
            _Blocked,
        )

    for status in (
        408,
        425,
        429,
        500,
        502,
        503,
        504,
        520,
        521,
        522,
        523,
        524,
    ):
        expect_error(
            status,
            False,
            _Retry,
        )

    expect_error(
        520,
        True,
        _NoRange,
    )

    for url in (
        "http://127.0.0.1/file",
        "http://localhost/file",
        "http://192.168.1.1/file",
        "http://[::1]/file",
        "file:///example",
    ):
        try:
            _check_url(url)

        except DownloadError:
            print(
                "PASS: Restricted address blocked."
            )

        else:
            raise RuntimeError(
                "Restricted URL validation failed."
            )

    print("=" * 60)
    print("ALL LOCAL HTTP RECOVERY TESTS PASSED")
    print("=" * 60)


# ============================================================
# Optional standalone self-test
# ============================================================

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO
    )

    _run_self_tests()
