"""
handlers/download.py

DiskwalaV2 asynchronous download engine.

Features:
    - Shared HTTP connection pool.
    - Normal, Fast and Max download modes.
    - Automatic single-stream fallback.
    - Parallel range downloads.
    - Safe interrupted download recovery.
    - Resolver-based URL refresh.
    - Disk-space verification.
    - File integrity verification.
    - Progress callbacks.
    - Cancellation and cleanup.
    - Sanitized diagnostic logging.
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
from dataclasses import dataclass
from email.message import Message
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp

from handlers import toolkits


log = logging.getLogger("download")

VERSION = "7.1"

MIB = 1024 * 1024

SPEED_CONNECTIONS = {
    "normal": 1,
    "fast": 8,
    "max": 16,
}

MAX_CONNECTIONS = 16

POOL_LIMIT = 64
POOL_PER_HOST = 48

BLOCK_SIZE = 512 * 1024
WRITE_BUFFER = 1024 * 1024

MIN_SPLIT_SIZE = 8 * MIB
MIN_SEGMENT_SIZE = 512 * 1024
MAX_SEGMENT_SIZE = 32 * MIB

DISK_CHECK_EVERY = 16 * MIB

MAX_RETRIES = 5
MAX_REFRESH_ATTEMPTS = 3
MAX_REDIRECTS = 8

CONNECT_TIMEOUT = 30
READ_TIMEOUT = 90
REFRESH_TIMEOUT = 180

PROGRESS_INTERVAL = 0.30

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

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

EXPIRED_STATUSES = {
    400,
    401,
    403,
    404,
    410,
}

REDIRECT_STATUSES = {
    301,
    302,
    303,
    307,
    308,
}

HTML_TYPES = {
    "text/html",
    "application/xhtml+xml",
}

SAFE_REDIRECT_HEADERS = {
    "accept",
    "accept-encoding",
    "user-agent",
    "range",
    "if-range",
}

ALLOWED_INPUT_HEADERS = {
    "accept",
    "user-agent",
    "referer",
    "origin",
    "cookie",
}

_SESSION = None
_SESSION_LOOP = None
_SESSION_RESOLVER = None


# ============================================================
# Exceptions
# ============================================================


class DownloadError(Exception):
    """A safe, user-facing download error."""


class LinkExpired(DownloadError):
    """The temporary download URL is unavailable."""


class NotAFile(DownloadError):
    """The server returned a page or error instead of a file."""


class _Changed(DownloadError):
    """The remote file identity changed."""


class _NoRange(Exception):
    """The server does not support the requested range."""

    def __init__(self, status=0):
        self.status = int(status or 0)
        super().__init__("Byte range unavailable.")


class _ReduceHeaders(Exception):
    """The server rejected oversized request headers."""

    status = 431


class _Retry(Exception):
    """A temporary transfer failure."""

    def __init__(self, status=0, delay=None):
        self.status = int(status or 0)
        self.delay = delay
        super().__init__("Temporary transfer failure.")


class _Refresh(Exception):
    """A new temporary download URL is required."""

    def __init__(self, status=0):
        self.status = int(status or 0)
        super().__init__("Download URL refresh required.")


NETWORK_ERRORS = (
    aiohttp.ClientError,
    asyncio.TimeoutError,
    asyncio.IncompleteReadError,
)

RECOVERABLE_ERRORS = (
    _Retry,
    _Refresh,
    _NoRange,
    _ReduceHeaders,
    NotAFile,
) + NETWORK_ERRORS


# ============================================================
# General utilities
# ============================================================


def _safe_int(value, default=0):
    try:
        if value is None:
            return default

        return max(0, int(value))

    except (ValueError, TypeError, OverflowError):
        return default


def _connection_count(value):
    if isinstance(value, str):
        mode = value.strip().lower()

        if mode in SPEED_CONNECTIONS:
            return SPEED_CONNECTIONS[mode]

    return max(
        1,
        min(MAX_CONNECTIONS, _safe_int(value, 1)),
    )


def _source_name(item):
    source = str(item.get("source") or "").lower()

    if source in {"diskwala", "terabox", "direct"}:
        return source

    return "unknown"


def _check_disk(needed=0):
    required = _safe_int(needed)

    if not toolkits.disk_fits(required):
        raise DownloadError(
            "The server does not have enough free disk space."
        )


def _delay(attempt, supplied=None):
    if supplied is not None:
        if supplied > 300:
            raise DownloadError(
                "The file server requested a long rate-limit delay. "
                "Please try again later."
            )

        return max(1.0, float(supplied))

    return min(
        20.0,
        float(2 ** max(0, attempt - 1)),
    )


def _retry_after(headers):
    value = str(
        headers.get("Retry-After") or ""
    ).strip()

    if not value:
        return None

    try:
        return max(1, int(value))

    except ValueError:
        try:
            date = parsedate_to_datetime(value)

            return max(
                1,
                int(date.timestamp() - time.time()),
            )

        except (
            ValueError,
            TypeError,
            OverflowError,
            OSError,
        ):
            return None


def _strong_etag(headers):
    value = str(
        headers.get("ETag") or ""
    ).strip()

    if len(value) < 2:
        return None

    if not (
        value.startswith('"')
        and value.endswith('"')
    ):
        return None

    if any(
        ord(char) < 32 or ord(char) == 127
        for char in value
    ):
        return None

    return value


# ============================================================
# Network destination validation
# ============================================================


def _ip_is_public(value):
    try:
        host = str(value).strip().strip("[]")

        if "%" in host:
            return False

        address = ipaddress.ip_address(host)

        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped:
                address = address.ipv4_mapped

            elif (
                address.sixtofour is not None
                or address.teredo is not None
                or address in ipaddress.ip_network(
                    "64:ff9b::/96"
                )
            ):
                return False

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
    """Only allow DNS results pointing to public addresses."""

    def __init__(self):
        self._resolver = aiohttp.ThreadedResolver()

    async def resolve(
        self,
        host,
        port=0,
        family=socket.AF_INET,
    ):
        records = await self._resolver.resolve(
            host,
            port,
            family,
        )

        allowed = [
            record
            for record in records
            if _ip_is_public(record["host"])
        ]

        if not allowed:
            raise OSError(
                errno.EACCES,
                "Restricted network destination.",
            )

        return allowed

    async def close(self):
        await self._resolver.close()


def _check_url(url):
    if not isinstance(url, str) or not url:
        raise DownloadError(
            "The download URL is missing."
        )

    if url != url.strip() or len(url) > 65536:
        raise DownloadError(
            "The download URL is invalid."
        )

    if "\\" in url or any(
        ord(char) < 32 or ord(char) == 127
        for char in url
    ):
        raise DownloadError(
            "The download URL contains invalid characters."
        )

    try:
        parsed = urlsplit(url)

        if parsed.scheme.lower() not in {"http", "https"}:
            raise DownloadError(
                "Only HTTP and HTTPS URLs are supported."
            )

        if (
            parsed.username is not None
            or parsed.password is not None
        ):
            raise DownloadError(
                "URLs containing login details are not supported."
            )

        host = parsed.hostname

        if not host or "%" in host:
            raise DownloadError(
                "The download server address is invalid."
            )

        if any(char.isspace() for char in host):
            raise DownloadError(
                "The download server address is invalid."
            )

        if parsed.port is not None:
            if not 1 <= parsed.port <= 65535:
                raise DownloadError(
                    "The download server port is invalid."
                )

        host = host.lower().rstrip(".")

        if (
            not host
            or host == "localhost"
            or host == "localhost.localdomain"
            or host.endswith(".localhost")
            or host.endswith(".local")
            or host.endswith(".internal")
        ):
            raise DownloadError(
                "Local network destinations are blocked."
            )

        try:
            ipaddress.ip_address(host)

        except ValueError:
            try:
                socket.inet_aton(host)

            except (OSError, ValueError, UnicodeError):
                return

            raise DownloadError(
                "Nonstandard numeric addresses are blocked."
            )

        if not _ip_is_public(host):
            raise DownloadError(
                "Private network destinations are blocked."
            )

    except DownloadError:
        raise

    except (ValueError, TypeError, UnicodeError):
        raise DownloadError(
            "The download URL is invalid."
        ) from None


def _origin(url):
    parsed = urlsplit(str(url))

    scheme = parsed.scheme.lower()

    return (
        scheme,
        (parsed.hostname or "").lower().rstrip("."),
        parsed.port or (443 if scheme == "https" else 80),
    )


# ============================================================
# Shared HTTP session
# ============================================================


def _get_session():
    global _SESSION
    global _SESSION_LOOP
    global _SESSION_RESOLVER

    loop = asyncio.get_running_loop()

    if _SESSION is not None and not _SESSION.closed:
        if _SESSION_LOOP is not loop:
            raise RuntimeError(
                "Download session belongs to another event loop."
            )

        return _SESSION

    _SESSION_RESOLVER = _PublicResolver()

    connector = aiohttp.TCPConnector(
        resolver=_SESSION_RESOLVER,
        limit=POOL_LIMIT,
        limit_per_host=POOL_PER_HOST,
        ttl_dns_cache=300,
        use_dns_cache=True,
        keepalive_timeout=45,
        enable_cleanup_closed=True,
        family=socket.AF_UNSPEC,
    )

    timeout = aiohttp.ClientTimeout(
        total=None,
        connect=CONNECT_TIMEOUT,
        sock_connect=CONNECT_TIMEOUT,
        sock_read=READ_TIMEOUT,
    )

    _SESSION = aiohttp.ClientSession(
        connector=connector,
        timeout=timeout,
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
        trust_env=False,
        raise_for_status=False,
        read_bufsize=256 * 1024,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        },
    )

    _SESSION_LOOP = loop

    log.info(
        "Download engine initialized | version=%s pool=%d",
        VERSION,
        POOL_LIMIT,
    )

    return _SESSION


@asynccontextmanager
async def _session(limit=None):
    yield _get_session()


async def close_session():
    global _SESSION
    global _SESSION_LOOP
    global _SESSION_RESOLVER

    session = _SESSION
    resolver = _SESSION_RESOLVER

    _SESSION = None
    _SESSION_LOOP = None
    _SESSION_RESOLVER = None

    try:
        if session is not None and not session.closed:
            await session.close()

    finally:
        if resolver is not None:
            await resolver.close()

    log.info("Download session closed.")


# ============================================================
# Request headers
# ============================================================


def _clean_headers(headers=None):
    result = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }

    if not isinstance(headers, dict):
        return result

    canonical = {
        "user-agent": "User-Agent",
        "accept": "Accept",
        "referer": "Referer",
        "origin": "Origin",
        "cookie": "Cookie",
    }

    for key, value in headers.items():
        if value is None:
            continue

        lower = str(key).strip().lower()

        if lower not in ALLOWED_INPUT_HEADERS:
            continue

        value = str(value).strip()

        if not value or len(value) > 16384:
            continue

        if any(
            ord(char) < 32 or ord(char) == 127
            for char in value
        ):
            continue

        if lower in {"referer", "origin"}:
            try:
                _check_url(value)

            except DownloadError:
                continue

        result[canonical[lower]] = value

    return result


def _item_headers(item, reduced=False):
    url = item.get("url")

    _check_url(url)

    headers = _clean_headers(
        item.get("headers") or {}
    )

    parsed = urlsplit(url)

    source = _source_name(item)

    cookie = headers.get("Cookie")

    if cookie:
        if (
            parsed.scheme.lower() != "https"
            or parsed.port not in (None, 443)
        ):
            headers.pop("Cookie", None)

        elif source == "terabox":
            from handlers import terabox

            host = (
                parsed.hostname or ""
            ).lower().rstrip(".")

            if not terabox._cookie_allowed(host):
                headers.pop("Cookie", None)

        elif source == "diskwala":
            # Keep credentials scoped to their originating host.
            origin = (
                headers.get("Origin")
                or headers.get("Referer")
            )

            if not origin or _origin(origin) != _origin(url):
                headers.pop("Cookie", None)

            else:
                entries = []

                for part in cookie.split(";"):
                    part = part.strip()

                    if "=" not in part:
                        continue

                    key = part.split("=", 1)[0].strip()

                    if key.lower() != "ndus":
                        entries.append(part)

                if entries:
                    headers["Cookie"] = "; ".join(entries)

                else:
                    headers.pop("Cookie", None)

        else:
            headers.pop("Cookie", None)

    if reduced:
        headers.pop("Referer", None)
        headers.pop("Origin", None)

        if len(headers.get("Cookie", "")) > 4096:
            headers.pop("Cookie", None)

    return headers


def _redirect_headers(headers):
    return {
        name: value
        for name, value in headers.items()
        if name.lower() in SAFE_REDIRECT_HEADERS
    }


# ============================================================
# HTTP requests and redirects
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

    for redirect_count in range(max_redirects + 1):
        _check_url(current)

        async with session.request(
            method,
            current,
            headers=request_headers,
            allow_redirects=False,
        ) as response:
            if response.status not in REDIRECT_STATUSES:
                yield response
                return

            location = response.headers.get("Location")

            if not location:
                raise DownloadError(
                    "The file server returned an invalid redirect."
                )

            if redirect_count >= max_redirects:
                raise DownloadError(
                    "The file server redirected too many times."
                )

            try:
                target = urljoin(
                    str(response.url),
                    location,
                )

                _check_url(target)

                previous = _origin(current)
                following = _origin(target)

            except (ValueError, TypeError, UnicodeError):
                raise DownloadError(
                    "The file server returned an invalid redirect."
                ) from None

            if (
                previous[0] == "https"
                and following[0] != "https"
            ):
                raise DownloadError(
                    "An insecure download redirect was blocked."
                )

            if previous != following:
                request_headers = _redirect_headers(
                    request_headers
                )

            current = target

    raise DownloadError(
        "The download server redirected too many times."
    )


# ============================================================
# HTTP response validation
# ============================================================


def _check_status(response, ranged=False):
    status = response.status

    if status in (200, 206):
        return

    # A failed range request does not necessarily mean
    # an ordinary download will fail.
    if ranged and status in {
        400,
        403,
        405,
        416,
        501,
    }:
        log.warning(
            "Range request rejected | HTTP=%d",
            status,
        )

        raise _NoRange(status)

    if status == 416:
        raise DownloadError(
            "The file server returned an invalid byte range."
        )

    if status == 431:
        raise _ReduceHeaders()

    if status in (204, 205):
        raise _Refresh(status)

    if status in EXPIRED_STATUSES:
        raise _Refresh(status)

    if status in RETRY_STATUSES:
        raise _Retry(
            status=status,
            delay=_retry_after(response.headers),
        )

    if status == 451:
        raise DownloadError(
            "The requested file is unavailable."
        )

    raise DownloadError(
        f"The file server returned HTTP {status}."
    )


def _check_content(response, item=None):
    item = item or {}

    content_type = str(
        response.headers.get("Content-Type", "")
    ).split(";", 1)[0].strip().lower()

    encoding = str(
        response.headers.get("Content-Encoding", "")
    ).strip().lower()

    if encoding not in ("", "identity"):
        raise DownloadError(
            "The server returned an unsupported encoded response."
        )

    disposition = str(
        response.headers.get("Content-Disposition", "")
    ).lower()

    attachment = "attachment" in disposition

    name = str(item.get("name") or "").lower()

    expected_type = str(
        item.get("content_type") or ""
    ).split(";", 1)[0].strip().lower()

    if content_type in HTML_TYPES:
        expected_html = (
            name.endswith((".html", ".htm", ".xhtml"))
            or expected_type in HTML_TYPES
        )

        if not attachment and not expected_html:
            raise NotAFile(
                "The file server returned a web page."
            )

    if content_type in {
        "application/json",
        "application/problem+json",
    }:
        expected_json = (
            name.endswith(".json")
            or expected_type == "application/json"
        )

        if not attachment and not expected_json:
            raise NotAFile(
                "The file server returned an error response."
            )

    return content_type


def _content_range(response):
    value = str(
        response.headers.get("Content-Range", "")
    ).strip()

    match = re.fullmatch(
        r"bytes\s+(\d+)-(\d+)/(\d+)",
        value,
        flags=re.IGNORECASE,
    )

    if not match:
        raise _NoRange(response.status)

    try:
        start, end, total = map(int, match.groups())

    except (ValueError, OverflowError):
        raise _NoRange(response.status) from None

    if (
        total <= 0
        or start < 0
        or end < start
        or end >= total
    ):
        raise _NoRange(response.status)

    length = response.content_length

    if length is not None and length != end - start + 1:
        raise _NoRange(response.status)

    return start, end, total


def filename_from_headers(
    headers,
    url,
    content_type="",
):
    disposition = headers.get(
        "Content-Disposition",
        "",
    )

    name = None

    if disposition:
        try:
            message = Message()

            message["Content-Disposition"] = disposition

            name = message.get_filename()

        except (ValueError, TypeError, UnicodeError):
            name = None

    if not name:
        try:
            path = unquote(
                urlsplit(str(url)).path
            )

            name = path.rsplit("/", 1)[-1]

        except (ValueError, TypeError, UnicodeError):
            name = None

    if not name:
        extension = mimetypes.guess_extension(
            content_type or ""
        ) or ""

        name = "file" + extension

    return toolkits.clean_filename(
        name,
        "file",
    )


# ============================================================
# Progress management
# ============================================================


class _Progress:
    def __init__(self, callback=None, total=0):
        self.callback = callback
        self.total = _safe_int(total)
        self.done = 0

        self._task = None
        self._closed = False
        self._last = None

    def start(self):
        if self.callback is not None:
            self._task = asyncio.create_task(
                self._run()
            )

    def set_total(self, value):
        value = _safe_int(value)

        if value:
            self.total = value

    def add(self, count):
        count = _safe_int(count)

        if self.total and self.done + count > self.total:
            raise DownloadError(
                "Downloaded data exceeds the expected file size."
            )

        self.done += count

    def reset(self):
        self.done = 0
        self._last = None

    async def _emit(self):
        if self.callback is None:
            return

        snapshot = (self.done, self.total)

        if snapshot == self._last:
            return

        self._last = snapshot

        try:
            result = self.callback(*snapshot)

            if inspect.isawaitable(result):
                await asyncio.wait_for(
                    result,
                    timeout=10,
                )

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            log.debug(
                "Progress callback failed | error=%s",
                type(exc).__name__,
            )

    async def _run(self):
        try:
            while not self._closed:
                await self._emit()

                await asyncio.sleep(
                    PROGRESS_INTERVAL
                )

        except asyncio.CancelledError:
            raise

    async def close(self, final=False):
        self._closed = True

        if self._task is not None:
            self._task.cancel()

            await asyncio.gather(
                self._task,
                return_exceptions=True,
            )

            self._task = None

        if final:
            self._last = None
            await self._emit()


# ============================================================
# Disk operations
# ============================================================


async def _disk_operation(function, *args):
    """
    Execute blocking disk work without blocking the event loop.

    Wait for active writes before allowing cancellation to
    close the corresponding file handle.
    """

    loop = asyncio.get_running_loop()

    future = loop.run_in_executor(
        None,
        function,
        *args,
    )

    try:
        return await asyncio.shield(future)

    except asyncio.CancelledError:
        try:
            await asyncio.shield(future)

        except Exception:
            pass

        raise


def _prepare_destination(dest, size=0):
    with open(dest, "wb") as handle:
        if size > 0:
            handle.truncate(size)


def _write_at(handle, position, data):
    handle.seek(position)

    written = handle.write(data)

    return written


@dataclass
class _Segment:
    start: int
    end: int
    position: int

    @property
    def complete(self):
        return self.position > self.end

    @property
    def remaining(self):
        return max(
            0,
            self.end - self.position + 1,
        )


def _segments(size, connections):
    connections = _connection_count(connections)

    segment_size = (
        size + connections - 1
    ) // connections

    segment_size = max(
        MIN_SEGMENT_SIZE,
        min(MAX_SEGMENT_SIZE, segment_size),
    )

    return [
        _Segment(
            start=start,
            end=min(size - 1, start + segment_size - 1),
            position=start,
        )
        for start in range(0, size, segment_size)
    ]


# ============================================================
# Download transfer
# ============================================================


class _Transfer:
    def __init__(
        self,
        item,
        dest,
        connections=16,
        progress=None,
    ):
        self.item = dict(item)
        self.dest = os.fspath(dest)

        self.connections = _connection_count(
            connections
        )

        self.expected = _safe_int(
            self.item.get("size")
        )

        self.progress = _Progress(
            progress,
            self.expected,
        )

        self.session = _get_session()

        self.parts = []
        self.etag = None

        self.full_position = 0
        self.full_etag = None
        self.full_ranges = False

        self.retries = 0
        self.refreshes = 0
        self.network_failures = 0

        self.reduced_headers = False
        self.last_disk_check = 0

        self.started = time.monotonic()

        self.last_status = 0
        self.last_error = None

        self.force_single = (
            self.connections == 1
            or 0 < self.expected < MIN_SPLIT_SIZE
            or self.item.get("ranges") is False
        )

        if self.force_single:
            self.connections = 1

    def _headers(self):
        return _item_headers(
            self.item,
            reduced=self.reduced_headers,
        )

    def _set_size(self, size):
        size = _safe_int(size)

        if not size:
            return

        if self.expected and size != self.expected:
            log.error(
                "FILE SIZE MISMATCH | expected=%d received=%d",
                self.expected,
                size,
            )

            raise _Changed(
                "The source file size changed during the download."
            )

        self.expected = size

        self.item["size"] = size

        self.progress.set_total(size)

    def _check_space(self):
        difference = (
            self.progress.done - self.last_disk_check
        )

        if difference >= DISK_CHECK_EVERY:
            _check_disk()

            self.last_disk_check = self.progress.done

    def _reduce_connections(self):
        previous = self.connections

        self.connections = max(
            1,
            previous // 2,
        )

        if previous != self.connections:
            log.warning(
                "Download connections reduced | %d -> %d",
                previous,
                self.connections,
            )

    async def _restart_single(self):
        self.parts.clear()

        self.etag = None

        self.full_position = 0
        self.full_etag = None
        self.full_ranges = False

        self.progress.reset()

        self.last_disk_check = 0

        await _disk_operation(
            _prepare_destination,
            self.dest,
            0,
        )

    async def _switch_to_single(self, reason):
        log.warning(
            "SINGLE STREAM FALLBACK | "
            "source=%s reason=%s previous_connections=%d",
            _source_name(self.item),
            reason,
            self.connections,
        )

        self.force_single = True
        self.connections = 1

        await self._restart_single()

    # --------------------------------------------------------
    # Temporary URL refresh
    # --------------------------------------------------------

    async def _refresh(self):
        if self.refreshes >= MAX_REFRESH_ATTEMPTS:
            raise LinkExpired(
                "The temporary download URL expired "
                "and could not be refreshed."
            )

        source = _source_name(self.item)

        if source not in {"diskwala", "terabox"}:
            raise LinkExpired(
                "The direct download URL expired."
            )

        from handlers import resolver

        self.refreshes += 1

        log.info(
            "URL REFRESH START | source=%s attempt=%d/%d",
            source,
            self.refreshes,
            MAX_REFRESH_ATTEMPTS,
        )

        try:
            fresh = await asyncio.wait_for(
                resolver.refresh_url(
                    dict(self.item)
                ),
                timeout=REFRESH_TIMEOUT,
            )

        except asyncio.CancelledError:
            raise

        except NETWORK_ERRORS:
            raise

        except Exception as exc:
            log.warning(
                "URL REFRESH FAILED | source=%s error=%s",
                source,
                type(exc).__name__,
            )

            raise LinkExpired(
                "The temporary download URL could not be refreshed."
            ) from None

        if not isinstance(fresh, dict) or not fresh.get("url"):
            raise LinkExpired(
                "The resolver did not return a usable download URL."
            )

        _check_url(fresh["url"])

        if fresh.get("source") and fresh["source"] != source:
            raise _Changed(
                "The refreshed file source does not match."
            )

        old_ref = self.item.get("ref") or {}
        new_ref = fresh.get("ref") or {}

        if not isinstance(old_ref, dict):
            old_ref = {}

        if not isinstance(new_ref, dict):
            new_ref = {}

        matching_id = False

        for key in ("file_id", "fs_id", "fid"):
            old_id = old_ref.get(key)
            new_id = new_ref.get(key)

            if old_id is None or new_id is None:
                continue

            if str(old_id) != str(new_id):
                raise _Changed(
                    "The refreshed URL points to a different file."
                )

            matching_id = True

        old_name = toolkits.clean_filename(
            self.item.get("name"),
            "file",
        )

        new_name = toolkits.clean_filename(
            fresh.get("name"),
            "file",
        )

        if (
            old_name != "file"
            and new_name != "file"
            and old_name != new_name
            and not matching_id
        ):
            raise _Changed(
                "The refreshed file identity could not be verified."
            )

        self._set_size(
            fresh.get("size")
        )

        updated = dict(self.item)

        updated.update(fresh)

        updated["source"] = source
        updated["name"] = old_name
        updated["size"] = self.expected

        updated["headers"] = dict(
            fresh.get("headers") or {}
        )

        updated["ref"] = {
            **old_ref,
            **new_ref,
        }

        self.item = updated

        self.reduced_headers = False

        log.info(
            "URL REFRESH SUCCESS | source=%s attempt=%d",
            source,
            self.refreshes,
        )

    # --------------------------------------------------------
    # Inspect support for parallel downloading
    # --------------------------------------------------------

    async def _inspect(self):
        headers = self._headers()

        headers["Range"] = "bytes=0-0"

        async with _Open(
            self.session,
            "GET",
            self.item["url"],
            headers,
        ) as response:
            self.last_status = response.status

            _check_status(
                response,
                ranged=True,
            )

            _check_content(
                response,
                self.item,
            )

            if response.status == 200:
                self._set_size(
                    response.content_length
                )

                raise _NoRange(200)

            if response.status != 206:
                raise _NoRange(response.status)

            start, end, total = _content_range(
                response
            )

            if start != 0 or end != 0:
                raise _NoRange(response.status)

            await response.content.readexactly(1)

            if await response.content.read(1):
                raise _NoRange(response.status)

            self._set_size(total)

            tag = _strong_etag(response.headers)

            if self.etag and tag != self.etag:
                raise _Changed(
                    "The source file changed during the download."
                )

            self.etag = tag

            return total, tag

    # --------------------------------------------------------
    # Write downloaded bytes
    # --------------------------------------------------------

    async def _write(
        self,
        handle,
        position,
        data,
    ):
        if not data:
            return 0

        self._check_space()

        written = await _disk_operation(
            _write_at,
            handle,
            position,
            data,
        )

        if written != len(data):
            raise DownloadError(
                "The server could not save all downloaded bytes."
            )

        self.progress.add(written)

        return written

    # --------------------------------------------------------
    # Single-stream download
    # --------------------------------------------------------

    async def _single(self):
        resume = bool(
            self.full_position
            and self.full_etag
            and self.full_ranges
            and (
                not self.expected
                or self.full_position < self.expected
            )
        )

        if self.full_position and not resume:
            await self._restart_single()

        headers = self._headers()

        if resume:
            headers["Range"] = (
                f"bytes={self.full_position}-"
            )

            headers["If-Range"] = self.full_etag

        log.info(
            "SINGLE DOWNLOAD | source=%s "
            "resume=%s position=%d expected=%d",
            _source_name(self.item),
            resume,
            self.full_position,
            self.expected,
        )

        async with _Open(
            self.session,
            "GET",
            self.item["url"],
            headers,
        ) as response:
            self.last_status = response.status

            _check_status(
                response,
                ranged=resume,
            )

            content_type = _check_content(
                response,
                self.item,
            )

            tag = _strong_etag(
                response.headers
            )

            log.info(
                "FILE RESPONSE | HTTP=%d length=%s type=%s",
                response.status,
                response.content_length,
                content_type[:80],
            )

            if response.status == 206:
                start, end, total = _content_range(
                    response
                )

                if start != self.full_position:
                    raise _NoRange(response.status)

                if end != total - 1:
                    raise _NoRange(response.status)

                if resume and tag != self.full_etag:
                    raise _Changed(
                        "The file identity changed while resuming."
                    )

                self._set_size(total)

                self.full_ranges = True

            elif response.status == 200:
                if resume:
                    if (
                        self.full_etag
                        and tag
                        and tag != self.full_etag
                    ):
                        raise _Changed(
                            "The source file changed while resuming."
                        )

                    await self._restart_single()

                self._set_size(
                    response.content_length
                )

                self.full_ranges = (
                    response.headers.get(
                        "Accept-Ranges",
                        "",
                    ).strip().lower() == "bytes"
                )

            else:
                raise DownloadError(
                    "The server returned an invalid download response."
                )

            self.full_etag = tag

            remaining = max(
                0,
                self.expected - self.full_position,
            )

            _check_disk(remaining)

            mode = "r+b" if self.full_position else "wb"

            with open(
                self.dest,
                mode,
                buffering=WRITE_BUFFER,
            ) as handle:
                async for data in response.content.iter_chunked(
                    BLOCK_SIZE
                ):
                    if not data:
                        continue

                    if (
                        self.expected
                        and self.full_position + len(data)
                        > self.expected
                    ):
                        raise DownloadError(
                            "The server returned more data than expected."
                        )

                    written = await self._write(
                        handle,
                        self.full_position,
                        data,
                    )

                    self.full_position += written

            if self.full_position <= 0:
                raise _Refresh(response.status)

            if (
                self.expected
                and self.full_position < self.expected
            ):
                log.warning(
                    "INCOMPLETE SINGLE DOWNLOAD | "
                    "received=%d expected=%d",
                    self.full_position,
                    self.expected,
                )

                raise _Retry()

            if not self.expected:
                self._set_size(
                    self.full_position
                )

    # --------------------------------------------------------
    # Parallel segment download
    # --------------------------------------------------------

    async def _download_segment(
        self,
        handle,
        part,
    ):
        if part.complete:
            return

        headers = self._headers()

        headers["Range"] = (
            f"bytes={part.position}-{part.end}"
        )

        if self.etag:
            headers["If-Range"] = self.etag

        async with _Open(
            self.session,
            "GET",
            self.item["url"],
            headers,
        ) as response:
            self.last_status = response.status

            _check_status(
                response,
                ranged=True,
            )

            if response.status != 206:
                received_tag = _strong_etag(
                    response.headers
                )

                if (
                    self.etag
                    and received_tag
                    and received_tag != self.etag
                ):
                    raise _Changed(
                        "The remote file changed during downloading."
                    )

                raise _NoRange(response.status)

            _check_content(
                response,
                self.item,
            )

            start, end, total = _content_range(
                response
            )

            if (
                start != part.position
                or end != part.end
            ):
                raise _NoRange(response.status)

            if total != self.expected:
                raise _Changed(
                    "The source file size changed during the download."
                )

            received_tag = _strong_etag(
                response.headers
            )

            if self.etag and received_tag != self.etag:
                raise _Changed(
                    "The source file identity changed during downloading."
                )

            async for data in response.content.iter_chunked(
                BLOCK_SIZE
            ):
                if not data:
                    continue

                if len(data) > part.remaining:
                    raise DownloadError(
                        "The file server returned an oversized segment."
                    )

                written = await self._write(
                    handle,
                    part.position,
                    data,
                )

                part.position += written

            if not part.complete:
                raise _Retry()

    async def _parallel_round(self):
        pending = [
            part
            for part in self.parts
            if not part.complete
        ]

        if not pending:
            return

        iterator = iter(pending)

        async def worker():
            with open(
                self.dest,
                "r+b",
                buffering=WRITE_BUFFER,
            ) as handle:
                while True:
                    part = next(iterator, None)

                    if part is None:
                        return

                    await self._download_segment(
                        handle,
                        part,
                    )

        count = min(
            self.connections,
            len(pending),
        )

        tasks = [
            asyncio.create_task(worker())
            for _ in range(count)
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

    async def _parallel(self):
        if not self.parts:
            size, tag = await self._inspect()

            if size < MIN_SPLIT_SIZE:
                raise _NoRange()

            if not tag:
                log.info(
                    "Parallel download disabled: "
                    "strong file validator unavailable."
                )

                raise _NoRange()

            _check_disk(size)

            await _disk_operation(
                _prepare_destination,
                self.dest,
                size,
            )

            self.parts = _segments(
                size,
                self.connections,
            )

            log.info(
                "PARALLEL DOWNLOAD | connections=%d "
                "segments=%d size=%d",
                self.connections,
                len(self.parts),
                size,
            )

        await self._parallel_round()

        if not all(
            part.complete
            for part in self.parts
        ):
            raise _Retry()

        if self.progress.done != self.expected:
            raise DownloadError(
                "The downloaded file segments are incomplete."
            )

    # --------------------------------------------------------
    # Automatic failure recovery
    # --------------------------------------------------------

    async def _recover(self, error):
        status = getattr(error, "status", 0)

        self.last_error = type(error).__name__

        if status:
            self.last_status = status

        log.warning(
            "DOWNLOAD RECOVERY | "
            "source=%s error=%s HTTP=%s "
            "retry=%d/%d refresh=%d/%d "
            "connections=%d single=%s "
            "downloaded=%d expected=%d",
            _source_name(self.item),
            self.last_error,
            status or "-",
            self.retries,
            MAX_RETRIES,
            self.refreshes,
            MAX_REFRESH_ATTEMPTS,
            self.connections,
            self.force_single,
            self.progress.done,
            self.expected,
        )

        # Range support is optional. Falling back from a
        # parallel probe does not consume a network retry.
        if isinstance(error, _NoRange):
            if not self.force_single:
                await self._switch_to_single(
                    "range-not-supported"
                )

                return

            if self.full_position:
                self.retries += 1

                if self.retries > MAX_RETRIES:
                    raise DownloadError(
                        "The interrupted download could not be resumed."
                    )

                await self._restart_single()

                return

            raise DownloadError(
                "The server returned an invalid byte range."
            )

        if isinstance(error, _ReduceHeaders):
            if self.reduced_headers:
                raise DownloadError(
                    "The file server rejected the request headers."
                )

            self.reduced_headers = True

            log.warning(
                "Retrying with reduced request headers."
            )

            return

        self.retries += 1

        if self.retries > MAX_RETRIES:
            if status == 429:
                raise DownloadError(
                    "The file server is rate limiting downloads."
                )

            if isinstance(error, asyncio.TimeoutError):
                raise DownloadError(
                    "The file server repeatedly timed out."
                )

            if isinstance(error, NotAFile):
                raise DownloadError(
                    "The file server repeatedly returned a web page "
                    "instead of a downloadable file."
                )

            if isinstance(error, _Refresh):
                raise LinkExpired(
                    "The temporary download URL is no longer available."
                )

            raise DownloadError(
                "The download failed after repeated attempts."
            )

        # A temporary URL expired or returned a page.
        if isinstance(error, (_Refresh, NotAFile)):
            source = _source_name(self.item)

            if source not in {"diskwala", "terabox"}:
                if isinstance(error, NotAFile):
                    raise DownloadError(
                        "The download server returned a web page."
                    )

                raise LinkExpired(
                    "The direct download URL is unavailable."
                )

            if status == 403 and not self.force_single:
                await self._switch_to_single(
                    "range-access-rejected"
                )

            await asyncio.sleep(
                min(3, self.retries)
            )

            await self._refresh()

            if self.parts:
                await self._inspect()

            elif self.full_position:
                if not (
                    self.full_etag
                    and self.full_ranges
                ):
                    await self._restart_single()

            return

        # HTTP rate limiting and temporary server errors.
        if isinstance(error, _Retry):
            if not self.force_single:
                if status in {429, 503}:
                    self._reduce_connections()

                if (
                    self.connections <= 1
                    or self.retries >= 3
                ):
                    await self._switch_to_single(
                        "repeated-http-failure"
                    )

            delay = _delay(
                self.retries,
                error.delay,
            )

            log.warning(
                "HTTP RETRY | status=%s delay=%.1fs",
                status or "-",
                delay,
            )

            await asyncio.sleep(delay)

            return

        # Transport-level interruptions.
        if isinstance(error, NETWORK_ERRORS):
            self.network_failures += 1

            if isinstance(
                error,
                (
                    aiohttp.ClientConnectorCertificateError,
                    aiohttp.ClientConnectorSSLError,
                ),
            ):
                raise DownloadError(
                    "The file server's secure connection "
                    "could not be verified."
                )

            if not self.force_single:
                if self.network_failures >= 2:
                    await self._switch_to_single(
                        "repeated-network-interruption"
                    )

                else:
                    self._reduce_connections()

                    if self.connections <= 1:
                        await self._switch_to_single(
                            "connection-reduction"
                        )

            delay = _delay(self.retries)

            log.warning(
                "NETWORK RETRY | error=%s delay=%.1fs",
                type(error).__name__,
                delay,
            )

            await asyncio.sleep(delay)

            return

        raise DownloadError(
            "The download could not be recovered."
        )

    # --------------------------------------------------------
    # Final verification
    # --------------------------------------------------------

    async def _verify(self):
        if not os.path.isfile(self.dest):
            raise DownloadError(
                "The downloaded file was not created."
            )

        actual = os.path.getsize(self.dest)

        if actual <= 0:
            raise DownloadError(
                "The downloaded file is empty."
            )

        if self.expected and actual != self.expected:
            raise DownloadError(
                "The downloaded file size does not match the original."
            )

        if actual != self.progress.done:
            raise DownloadError(
                "The downloaded byte count is incomplete."
            )

        if self.parts and any(
            not part.complete
            for part in self.parts
        ):
            raise DownloadError(
                "One or more file segments were not completed."
            )

        self.progress.set_total(actual)

        return actual

    # --------------------------------------------------------
    # Main transfer loop
    # --------------------------------------------------------

    async def run(self):
        _check_url(
            self.item.get("url")
        )

        _check_disk(self.expected)

        completed = False

        self.progress.start()

        log.info(
            "DOWNLOAD START | "
            "version=%s source=%s "
            "expected=%d connections=%d single=%s",
            VERSION,
            _source_name(self.item),
            self.expected,
            self.connections,
            self.force_single,
        )

        try:
            while True:
                try:
                    if self.force_single:
                        await self._single()

                    else:
                        await self._parallel()

                    written = await self._verify()

                    completed = True

                    elapsed = max(
                        0.001,
                        time.monotonic() - self.started,
                    )

                    speed = written / elapsed / MIB

                    log.info(
                        "DOWNLOAD SUCCESS | "
                        "source=%s bytes=%d "
                        "elapsed=%.2fs speed=%.2fMiB/s "
                        "retries=%d refreshes=%d",
                        _source_name(self.item),
                        written,
                        elapsed,
                        speed,
                        self.retries,
                        self.refreshes,
                    )

                    return written

                except asyncio.CancelledError:
                    raise

                except _Changed:
                    raise

                except RECOVERABLE_ERRORS as error:
                    pending_error = error

                    while True:
                        try:
                            await self._recover(
                                pending_error
                            )

                            break

                        except asyncio.CancelledError:
                            raise

                        except _Changed:
                            raise

                        except RECOVERABLE_ERRORS as next_error:
                            pending_error = next_error

        except asyncio.CancelledError:
            log.info(
                "DOWNLOAD CANCELLED | source=%s bytes=%d",
                _source_name(self.item),
                self.progress.done,
            )

            raise

        except DownloadError as exc:
            log.error(
                "DOWNLOAD FAILED | "
                "source=%s error=%s "
                "last_error=%s HTTP=%s "
                "retries=%d refreshes=%d "
                "downloaded=%d expected=%d "
                "single=%s elapsed=%.2fs reason=%s",
                _source_name(self.item),
                type(exc).__name__,
                self.last_error or "-",
                self.last_status or "-",
                self.retries,
                self.refreshes,
                self.progress.done,
                self.expected,
                self.force_single,
                time.monotonic() - self.started,
                str(exc),
            )

            raise

        except OSError as exc:
            log.error(
                "DOWNLOAD DISK ERROR | "
                "errno=%s error=%s",
                exc.errno,
                type(exc).__name__,
            )

            if exc.errno == errno.ENOSPC:
                raise DownloadError(
                    "The server does not have enough free disk space."
                ) from None

            if exc.errno in {
                errno.EACCES,
                errno.EPERM,
                errno.EROFS,
            }:
                raise DownloadError(
                    "The server cannot write to the download directory."
                ) from None

            raise DownloadError(
                "The server could not save the downloaded file."
            ) from None

        finally:
            try:
                await self.progress.close(
                    final=completed
                )

            finally:
                if not completed:
                    toolkits.remove_file(self.dest)


# ============================================================
# Direct URL probing
# ============================================================


async def probe(
    session,
    url,
    headers=None,
    check_html=True,
    use_range=True,
):
    """
    Inspect a direct download URL without saving the file.
    """

    _check_url(url)

    active_headers = _clean_headers(headers)

    ranged = bool(use_range)

    attempts = 0
    reduced = False

    while True:
        request_headers = dict(active_headers)

        if ranged:
            request_headers["Range"] = "bytes=0-0"

        try:
            async with _Open(
                session,
                "GET",
                url,
                request_headers,
            ) as response:
                _check_status(
                    response,
                    ranged=ranged,
                )

                if check_html:
                    content_type = _check_content(
                        response
                    )

                else:
                    content_type = response.headers.get(
                        "Content-Type",
                        "",
                    ).split(";", 1)[0].strip().lower()

                if response.status == 206:
                    start, end, size = _content_range(
                        response
                    )

                    if start != 0:
                        raise _NoRange(response.status)

                    ranges = True

                else:
                    size = _safe_int(
                        response.content_length
                    )

                    ranges = False

                return {
                    "url": str(response.url),
                    "size": size,
                    "ranges": ranges,
                    "content_type": content_type,
                    "name": filename_from_headers(
                        response.headers,
                        response.url,
                        content_type,
                    ),
                    "etag": _strong_etag(
                        response.headers
                    ),
                }

        except asyncio.CancelledError:
            raise

        except _NoRange:
            if not ranged:
                raise DownloadError(
                    "The file server returned an invalid response."
                ) from None

            log.info(
                "URL probe switching to ordinary GET."
            )

            ranged = False

        except _Refresh as exc:
            log.warning(
                "URL PROBE UNAVAILABLE | HTTP=%s",
                exc.status,
            )

            raise LinkExpired(
                "The direct download URL is unavailable."
            ) from None

        except _ReduceHeaders:
            if reduced:
                raise DownloadError(
                    "The file server rejected the request headers."
                ) from None

            reduced = True
            active_headers = _clean_headers()

        except (_Retry,) + NETWORK_ERRORS as exc:
            attempts += 1

            if attempts > MAX_RETRIES:
                raise DownloadError(
                    "The file server is temporarily unavailable."
                ) from None

            delay = _delay(
                attempts,
                getattr(exc, "delay", None),
            )

            log.warning(
                "URL PROBE RETRY | "
                "attempt=%d error=%s HTTP=%s delay=%.1fs",
                attempts,
                type(exc).__name__,
                getattr(exc, "status", 0) or "-",
                delay,
            )

            await asyncio.sleep(delay)


async def probe_item(url):
    """
    Return a direct-file item compatible with handlers/resolver.py.
    """

    _check_url(url)

    async with _session() as session:
        details = await probe(
            session=session,
            url=url,
            headers={},
            check_html=True,
            use_range=True,
        )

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
        "ranges": details["ranges"],
        "media": toolkits.media_type(
            name,
            content_type,
        ),
    }


# ============================================================
# Public download entry point
# ============================================================


async def fetch(
    item,
    dest,
    connections=16,
    progress=None,
):
    """
    Download a resolved file into dest.

    Parameters
    ----------
    item:
        Dictionary returned by the existing resolver.

    dest:
        Destination file path.

    connections:
        1, 8, 16, or normal/fast/max.

    progress:
        Optional synchronous or asynchronous callback:
        progress(downloaded_bytes, total_bytes)

    Returns
    -------
    int
        Number of verified downloaded bytes.
    """

    if not isinstance(item, dict):
        raise DownloadError(
            "Invalid download information."
        )

    if not item.get("url"):
        raise DownloadError(
            "The download URL is missing."
        )

    if not dest:
        raise DownloadError(
            "The download destination is missing."
        )

    _check_url(item["url"])

    try:
        transfer = _Transfer(
            item=item,
            dest=dest,
            connections=connections,
            progress=progress,
        )

        return await transfer.run()

    except asyncio.CancelledError:
        toolkits.remove_file(dest)

        raise

    except DownloadError:
        toolkits.remove_file(dest)

        raise

    except NETWORK_ERRORS as exc:
        toolkits.remove_file(dest)

        log.error(
            "UNRECOVERED NETWORK ERROR | "
            "source=%s error=%s",
            _source_name(item),
            type(exc).__name__,
        )

        raise DownloadError(
            "The download connection was interrupted."
        ) from None

    except OSError as exc:
        toolkits.remove_file(dest)

        log.error(
            "UNRECOVERED DISK ERROR | errno=%s",
            exc.errno,
        )

        if exc.errno == errno.ENOSPC:
            raise DownloadError(
                "The server does not have enough free disk space."
            ) from None

        raise DownloadError(
            "The server could not save the downloaded file."
        ) from None

    except Exception as exc:
        toolkits.remove_file(dest)

        log.error(
            "UNEXPECTED DOWNLOAD ERROR | "
            "source=%s error=%s",
            _source_name(item),
            type(exc).__name__,
        )

        raise DownloadError(
            "An unexpected download error occurred."
        ) from None
