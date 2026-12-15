"""
handlers/download.py

Asynchronous HTTP download engine.

Features:
    - Shared aiohttp connection pool.
    - Normal, Fast and Max speed modes.
    - Parallel HTTP Range requests.
    - Adaptive connection reduction.
    - Bounded HTTP retries.
    - Resolver-based signed URL refresh.
    - Safe partial-range recovery.
    - Public-network-only HTTP requests.
    - Cross-origin credential protection.
    - Non-blocking progress reporting.
    - Disk-space checks.
    - Cancellation and cleanup.
    - Downloaded-file verification.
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

VERSION = "7.0"

MIB = 1024 * 1024

SPEED_CONNECTIONS = {
    "normal": 1,
    "fast": 8,
    "max": 16,
}

MAX_CONNECTIONS = 16

POOL_LIMIT = 64
POOL_PER_HOST = 48

BLOCK_SIZE = MIB
WRITE_BUFFER = 4 * MIB

MIN_SPLIT_SIZE = 8 * MIB
MIN_SEGMENT_SIZE = 512 * 1024
MAX_SEGMENT_SIZE = 32 * MIB

DISK_CHECK_EVERY = 32 * MIB

MAX_RETRIES = 5
MAX_REFRESH_ATTEMPTS = 3
MAX_REDIRECTS = 8

CONNECT_TIMEOUT = 30
READ_TIMEOUT = 90

PROGRESS_INTERVAL = 0.25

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
    "user-agent",
    "accept",
    "accept-encoding",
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


class DownloadError(Exception):
    """A download failed without exposing sensitive details."""


class LinkExpired(DownloadError):
    """A temporary download URL is unavailable."""


class NotAFile(DownloadError):
    """The response appears to be a page rather than a file."""


class _NoRange(Exception):
    """The server does not support the requested byte range."""


class _Changed(DownloadError):
    """The source file changed during the transfer."""


class _Retry(Exception):
    """A temporary HTTP or network failure."""

    def __init__(self, status=0, delay=None):
        self.status = int(status or 0)
        self.delay = delay
        super().__init__("Temporary download failure.")


class _Refresh(Exception):
    """The resolver must obtain a fresh direct URL."""

    def __init__(self, status=0):
        self.status = int(status or 0)
        super().__init__("The download URL requires refreshing.")


class _ReduceHeaders(Exception):
    """The server rejected the request header size."""


def _safe_int(value, default=0):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return default


def _ip_is_public(value):
    try:
        host = str(value).strip().strip("[]")

        if "%" in host:
            return False

        address = ipaddress.ip_address(host)

        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped:
                address = address.ipv4_mapped

            elif address.sixtofour is not None:
                return False

            elif address.teredo is not None:
                return False

            elif address in ipaddress.ip_network(
                "64:ff9b::/96"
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

    except (TypeError, ValueError):
        return False


class _PublicResolver(aiohttp.abc.AbstractResolver):
    """
    Resolve DNS at connection time and only return public addresses.

    This prevents a hostname from resolving to a local or restricted
    destination after the initial URL validation.
    """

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
    """
    Validate a URL before sending a request.

    Hostnames are additionally checked by _PublicResolver when
    aiohttp establishes the actual network connection.
    """

    if not isinstance(url, str):
        raise DownloadError(
            "The download URL is missing."
        )

    if not url or url != url.strip():
        raise DownloadError(
            "The download URL is invalid."
        )

    if len(url) > 65536:
        raise DownloadError(
            "The download URL is too long."
        )

    if "\\" in url:
        raise DownloadError(
            "The download URL is invalid."
        )

    if any(
        ord(char) < 32 or ord(char) == 127
        for char in url
    ):
        raise DownloadError(
            "The download URL contains invalid characters."
        )

    try:
        parsed = urlsplit(url)

        if parsed.scheme.lower() not in {
            "http",
            "https",
        }:
            raise DownloadError(
                "Only HTTP and HTTPS downloads are supported."
            )

        if (
            parsed.username is not None
            or parsed.password is not None
        ):
            raise DownloadError(
                "URLs containing login details are not supported."
            )

        host = parsed.hostname

        if not host:
            raise DownloadError(
                "The download server is missing."
            )

        if "%" in host:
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

            except (
                OSError,
                ValueError,
                UnicodeError,
            ):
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

    except (
        ValueError,
        TypeError,
        UnicodeError,
    ):
        raise DownloadError(
            "The download URL is invalid."
        ) from None


def _origin(url):
    parsed = urlsplit(str(url))

    return (
        parsed.scheme.lower(),
        (parsed.hostname or "").lower().rstrip("."),
        parsed.port
        or (
            443
            if parsed.scheme.lower() == "https"
            else 80
        ),
    )


def _get_session():
    """
    Return the shared download session for the running event loop.
    """

    global _SESSION
    global _SESSION_LOOP
    global _SESSION_RESOLVER

    loop = asyncio.get_running_loop()

    if _SESSION is not None and not _SESSION.closed:
        if _SESSION_LOOP is not loop:
            raise RuntimeError(
                "The download session belongs to another event loop."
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
        trust_env=False,
        auto_decompress=False,
        raise_for_status=False,
        read_bufsize=256 * 1024,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        },
    )

    _SESSION_LOOP = loop

    return _SESSION


@asynccontextmanager
async def _session(limit=None):
    """
    Compatibility context manager.

    The shared session is closed by close_session(), not at the
    end of an individual file download.
    """

    session = _get_session()

    yield session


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

        if not value:
            continue

        if len(value) > 16384:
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
    headers = _clean_headers(
        item.get("headers") or {}
    )

    url = item.get("url")

    _check_url(url)

    parsed = urlsplit(url)

    source = str(
        item.get("source") or ""
    ).lower()

    cookie = headers.get("Cookie")

    if cookie:
        if parsed.scheme.lower() != "https":
            headers.pop("Cookie", None)

        elif source == "terabox":
            from handlers import terabox

            host = (
                parsed.hostname or ""
            ).lower().rstrip(".")

            if not terabox._cookie_allowed(host):
                headers.pop("Cookie", None)

            elif parsed.port not in (None, 443):
                headers.pop("Cookie", None)

        elif source == "diskwala":
            parts = []

            for entry in cookie.split(";"):
                entry = entry.strip()

                if not entry or "=" not in entry:
                    continue

                name = entry.split("=", 1)[0].strip()

                if name.lower() == "ndus":
                    continue

                parts.append(entry)

            if parts:
                headers["Cookie"] = "; ".join(parts)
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
        key: value
        for key, value in headers.items()
        if key.lower() in SAFE_REDIRECT_HEADERS
    }


@asynccontextmanager
async def _Open(
    session,
    method,
    url,
    headers=None,
    max_redirects=MAX_REDIRECTS,
):
    """
    Follow redirects manually.

    Never forward cookies or identifying request headers when a
    redirect crosses an origin boundary.
    """

    current = str(url)
    request_headers = dict(headers or {})

    for index in range(max_redirects + 1):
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

            location = response.headers.get(
                "Location"
            )

            if not location:
                raise DownloadError(
                    "The download server returned an invalid redirect."
                )

            if index >= max_redirects:
                raise DownloadError(
                    "The download server redirected too many times."
                )

            try:
                target = urljoin(
                    str(response.url),
                    location,
                )

                _check_url(target)

                old_origin = _origin(current)
                new_origin = _origin(target)

            except (
                TypeError,
                ValueError,
                UnicodeError,
            ):
                raise DownloadError(
                    "The download redirect is invalid."
                ) from None

            if (
                old_origin[0] == "https"
                and new_origin[0] != "https"
            ):
                raise DownloadError(
                    "An insecure download redirect was blocked."
                )

            if old_origin != new_origin:
                request_headers = _redirect_headers(
                    request_headers
                )

            current = target

    raise DownloadError(
        "The download server returned too many redirects."
    )


def _retry_after(headers):
    value = str(
        headers.get("Retry-After") or ""
    ).strip()

    if not value:
        return None

    try:
        seconds = int(value)

    except ValueError:
        try:
            date = parsedate_to_datetime(value)

            seconds = int(
                date.timestamp() - time.time()
            )

        except (
            ValueError,
            TypeError,
            OverflowError,
            OSError,
        ):
            return None

    return max(1, seconds)


def _check_status(response, ranged=False):
    status = response.status

    if status in (200, 206):
        return

    if status == 416:
        raise _NoRange()

    if status == 431:
        raise _ReduceHeaders()

    if status in (204, 205):
        raise _Refresh(status)

    if status in EXPIRED_STATUSES:
        raise _Refresh(status)

    if status in RETRY_STATUSES:
        raise _Retry(
            status,
            _retry_after(response.headers),
        )

    if status in (405, 501) and ranged:
        raise _NoRange()

    if status == 451:
        raise DownloadError(
            "The requested file is unavailable."
        )

    raise DownloadError(
        f"The download server returned HTTP {status}."
    )


def _check_content(response, item=None):
    content_type = response.headers.get(
        "Content-Type",
        "",
    ).split(";", 1)[0].strip().lower()

    encoding = response.headers.get(
        "Content-Encoding",
        "",
    ).strip().lower()

    if encoding not in ("", "identity"):
        raise DownloadError(
            "The server returned an unsupported encoded response."
        )

    disposition = response.headers.get(
        "Content-Disposition",
        "",
    ).lower()

    attached = "attachment" in disposition

    name = str(
        (item or {}).get("name") or ""
    ).lower()

    expected_type = str(
        (item or {}).get("content_type") or ""
    ).split(";", 1)[0].lower()

    if content_type in HTML_TYPES:
        expected_html = (
            name.endswith((".html", ".htm", ".xhtml"))
            or expected_type in HTML_TYPES
        )

        if not attached and not expected_html:
            raise NotAFile(
                "The download server returned a web page."
            )

    if content_type in {
        "application/json",
        "application/problem+json",
    }:
        expected_json = (
            name.endswith(".json")
            or expected_type == "application/json"
        )

        if not attached and not expected_json:
            raise NotAFile(
                "The server returned an error response."
            )

    return content_type


def _strong_etag(headers):
    value = str(
        headers.get("ETag") or ""
    ).strip()

    if (
        len(value) >= 2
        and value.startswith('"')
        and value.endswith('"')
        and not any(
            ord(char) < 32 or ord(char) == 127
            for char in value
        )
    ):
        return value

    return None


def _content_range(response):
    value = response.headers.get(
        "Content-Range",
        "",
    ).strip()

    match = re.fullmatch(
        r"bytes\s+(\d+)-(\d+)/(\d+)",
        value,
        flags=re.IGNORECASE,
    )

    if not match:
        raise _NoRange()

    start, end, total = (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
    )

    if (
        total <= 0
        or start < 0
        or end < start
        or end >= total
    ):
        raise _NoRange()

    length = response.content_length

    if (
        length is not None
        and length != end - start + 1
    ):
        raise _NoRange()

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

        except (
            TypeError,
            ValueError,
            UnicodeError,
        ):
            name = None

    if not name:
        try:
            name = unquote(
                urlsplit(str(url)).path
            ).rsplit("/", 1)[-1]

        except (
            TypeError,
            ValueError,
            UnicodeError,
        ):
            name = None

    if not name:
        extension = (
            mimetypes.guess_extension(
                content_type or ""
            )
            or ""
        )

        name = "file" + extension

    return toolkits.clean_filename(
        name,
        "file",
    )


def _check_disk(needed=0):
    required = max(
        0,
        _safe_int(needed),
    )

    if not toolkits.disk_fits(required):
        raise DownloadError(
            "The server does not have enough free disk space."
        )


def _delay(attempt, supplied=None):
    if supplied is not None:
        if supplied > 300:
            raise DownloadError(
                "The server rate limit is too long. "
                "Please try again later."
            )

        return max(
            1.0,
            float(supplied),
        )

    return min(
        20.0,
        float(2 ** max(0, attempt - 1)),
    )


class _Progress:
    """
    Aggregate committed byte counts from all workers.

    Progress callbacks run separately from transfer workers.
    """

    def __init__(self, callback, total=0):
        self.callback = callback

        self.done = 0
        self.total = _safe_int(total)

        self._task = None
        self._closed = False
        self._dirty = False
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

        self._dirty = True

    def add(self, count):
        count = _safe_int(count)

        self.done += count

        if self.total and self.done > self.total:
            raise DownloadError(
                "The downloaded byte count exceeds the file size."
            )

        self._dirty = True

    def reset(self):
        self.done = 0
        self._dirty = True

    async def _emit(self):
        if self.callback is None:
            return

        snapshot = (
            self.done,
            self.total,
        )

        if snapshot == self._last:
            return

        self._last = snapshot

        try:
            result = self.callback(
                snapshot[0],
                snapshot[1],
            )

            if inspect.isawaitable(result):
                await result

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            log.debug(
                "Progress callback unavailable: %s",
                type(exc).__name__,
            )

    async def _run(self):
        while not self._closed:
            if self._dirty:
                self._dirty = False

                await self._emit()

            await asyncio.sleep(
                PROGRESS_INTERVAL
            )

    async def close(self, final=False):
        self._closed = True

        if self._task is not None:
            self._task.cancel()

            await asyncio.gather(
                self._task,
                return_exceptions=True,
            )

            self._task = None

        if final and self.callback is not None:
            try:
                await asyncio.wait_for(
                    self._emit(),
                    timeout=0.5,
                )

            except asyncio.TimeoutError:
                pass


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
    if size <= 0:
        return []

    desired = max(
        1,
        connections * 2,
    )

    block = (
        size + desired - 1
    ) // desired

    block = max(
        MIN_SEGMENT_SIZE,
        min(
            MAX_SEGMENT_SIZE,
            block,
        ),
    )

    result = []

    for start in range(0, size, block):
        end = min(
            size,
            start + block,
        ) - 1

        result.append(
            _Segment(
                start=start,
                end=end,
                position=start,
            )
        )

    return result


async def _disk_operation(function, *args):
    """
    Complete an active filesystem operation before propagating
    cancellation, preventing background writes into deleted files.
    """

    task = asyncio.create_task(
        asyncio.to_thread(
            function,
            *args,
        )
    )

    try:
        return await asyncio.shield(task)

    except asyncio.CancelledError:
        await asyncio.gather(
            task,
            return_exceptions=True,
        )

        raise


def _write_at(handle, position, data):
    handle.seek(position)

    view = memoryview(data)

    written = 0

    while written < len(view):
        count = handle.write(
            view[written:]
        )

        if count is None or count <= 0:
            raise OSError(
                "Unable to write download data."
            )

        written += count

    return written


def _prepare_destination(dest, size=0):
    with open(
        dest,
        "wb",
        buffering=WRITE_BUFFER,
    ) as output:
        if size:
            output.truncate(size)


class _Transfer:
    """
    Per-file transfer state, including partial segment positions
    and URL refresh history.
    """

    def __init__(
        self,
        item,
        dest,
        connections,
        progress,
    ):
        self.item = dict(item)
        self.dest = os.fspath(dest)

        self.connections = max(
            1,
            min(
                MAX_CONNECTIONS,
                _safe_int(connections) or 1,
            ),
        )

        self.expected = _safe_int(
            self.item.get("size")
        )

        self.progress = _Progress(
            progress,
            self.expected,
        )

        self.session = _get_session()

        self.etag = None

        self.parts = []

        self.refreshes = 0
        self.retries = 0

        self.reduced_headers = False

        self.last_disk_check = 0

        self.force_single = (
            self.connections == 1
        )

        self.full_position = 0
        self.full_etag = None
        self.full_ranges = False

    def _headers(self):
        return _item_headers(
            self.item,
            reduced=self.reduced_headers,
        )

    def _set_size(self, size):
        size = _safe_int(size)

        if not size:
            return

        if self.expected and self.expected != size:
            raise _Changed(
                "The source file size changed during the download."
            )

        self.expected = size

        self.item["size"] = size

        self.progress.set_total(size)

    def _check_space(self):
        if (
            self.progress.done - self.last_disk_check
            >= DISK_CHECK_EVERY
        ):
            _check_disk()

            self.last_disk_check = (
                self.progress.done
            )

    def _reduce_connections(self):
        previous = self.connections

        self.connections = max(
            1,
            self.connections // 2,
        )

        if self.connections != previous:
            log.info(
                "Download concurrency reduced: %d -> %d",
                previous,
                self.connections,
            )

    async def _refresh(self):
        if self.refreshes >= MAX_REFRESH_ATTEMPTS:
            raise DownloadError(
                "The temporary download URL expired "
                "and could not be refreshed."
            )

        source = self.item.get("source")

        if source not in {
            "diskwala",
            "terabox",
        }:
            raise LinkExpired(
                "The direct download link expired."
            )

        from handlers import resolver

        self.refreshes += 1

        fresh = await asyncio.wait_for(
            resolver.refresh_url(
                dict(self.item)
            ),
            timeout=180,
        )

        if (
            not isinstance(fresh, dict)
            or not fresh.get("url")
        ):
            raise DownloadError(
                "The temporary download URL expired "
                "and could not be refreshed."
            )

        _check_url(
            fresh["url"]
        )

        if (
            fresh.get("source")
            and fresh.get("source") != source
        ):
            raise _Changed(
                "The refreshed file source does not match."
            )

        old_ref = self.item.get("ref") or {}
        new_ref = fresh.get("ref") or {}

        if not isinstance(old_ref, dict):
            old_ref = {}

        if not isinstance(new_ref, dict):
            new_ref = {}

        for key in (
            "file_id",
            "fs_id",
            "fid",
        ):
            old_id = old_ref.get(key)
            new_id = new_ref.get(key)

            if (
                old_id is not None
                and new_id is not None
                and str(old_id) != str(new_id)
            ):
                raise _Changed(
                    "The refreshed link points to another file."
                )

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
            and not any(
                old_ref.get(key)
                and str(old_ref.get(key))
                == str(new_ref.get(key))
                for key in (
                    "file_id",
                    "fs_id",
                    "fid",
                )
            )
        ):
            raise _Changed(
                "The refreshed file identity could not be verified."
            )

        self._set_size(
            fresh.get("size")
        )

        updated = dict(self.item)

        updated.update(fresh)

        updated["headers"] = dict(
            fresh.get("headers") or {}
        )

        updated["ref"] = {
            **old_ref,
            **new_ref,
        }

        updated["name"] = old_name
        updated["size"] = self.expected
        updated["source"] = source

        self.item = updated

        self.reduced_headers = False

        log.info(
            "Download URL refreshed | source=%s attempt=%d",
            source,
            self.refreshes,
        )

    async def _inspect(self):
        """
        Check whether the server actually supports byte ranges.
        """

        headers = self._headers()

        headers["Range"] = "bytes=0-0"

        async with _Open(
            self.session,
            "GET",
            self.item["url"],
            headers,
        ) as response:
            _check_status(
                response,
                ranged=True,
            )

            _check_content(
                response,
                self.item,
            )

            if response.status != 206:
                if response.status == 200:
                    self._set_size(
                        response.content_length
                    )

                raise _NoRange()

            start, end, total = _content_range(
                response
            )

            if start != 0 or end != 0:
                raise _NoRange()

            data = await response.content.readexactly(
                1
            )

            if len(data) != 1:
                raise _Retry()

            if await response.content.read(1):
                raise _NoRange()

            self._set_size(total)

            tag = _strong_etag(
                response.headers
            )

            if self.etag and tag != self.etag:
                raise _Changed(
                    "The source file changed during the download."
                )

            self.etag = tag

            return total, tag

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
                        "The source file changed during the download."
                    )

                raise _NoRange()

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
                raise _NoRange()

            if total != self.expected:
                raise _Changed(
                    "The source file size changed during the download."
                )

            received_tag = _strong_etag(
                response.headers
            )

            if self.etag and received_tag != self.etag:
                raise _Changed(
                    "The source file identity changed during the download."
                )

            async for data in response.content.iter_chunked(
                BLOCK_SIZE
            ):
                if not data:
                    continue

                if len(data) > part.remaining:
                    raise DownloadError(
                        "The server returned an oversized file segment."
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
                    part = next(
                        iterator,
                        None,
                    )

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
            asyncio.create_task(
                worker()
            )
            for _ in range(count)
        ]

        try:
            await asyncio.gather(
                *tasks
            )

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

            if (
                size < MIN_SPLIT_SIZE
                or not tag
            ):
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
                "Parallel download | connections=%d segments=%d",
                self.connections,
                len(self.parts),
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

    async def _restart_single(self):
        self.parts.clear()

        self.full_position = 0
        self.full_etag = None
        self.full_ranges = False

        self.etag = None

        self.progress.reset()

        self.last_disk_check = 0

        await _disk_operation(
            _prepare_destination,
            self.dest,
            0,
        )

    async def _single(self):
        resume = bool(
            self.full_position
            and self.full_etag
            and self.full_ranges
        )

        if self.full_position and not resume:
            await self._restart_single()

        headers = self._headers()

        if resume:
            headers["Range"] = (
                f"bytes={self.full_position}-"
            )

            headers["If-Range"] = self.full_etag

        async with _Open(
            self.session,
            "GET",
            self.item["url"],
            headers,
        ) as response:
            _check_status(
                response,
                ranged=resume,
            )

            _check_content(
                response,
                self.item,
            )

            tag = _strong_etag(
                response.headers
            )

            if response.status == 206:
                start, end, total = _content_range(
                    response
                )

                if start != self.full_position:
                    raise _NoRange()

                if end != total - 1:
                    raise _NoRange()

                if resume and tag != self.full_etag:
                    raise _Changed(
                        "The source file changed during the download."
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
                            "The source file changed during the download."
                        )

                    await self._restart_single()

                self._set_size(
                    response.content_length
                )

                self.full_ranges = (
                    response.headers.get(
                        "Accept-Ranges",
                        "",
                    ).lower()
                    == "bytes"
                )

            else:
                raise DownloadError(
                    "The server returned an invalid download response."
                )

            self.full_etag = tag

            if self.expected:
                remaining = max(
                    0,
                    self.expected - self.full_position,
                )

                _check_disk(remaining)

            else:
                _check_disk()

            mode = (
                "r+b"
                if self.full_position
                else "wb"
            )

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
                raise _Refresh(
                    response.status
                )

            if (
                self.expected
                and self.full_position < self.expected
            ):
                raise _Retry()

            if not self.expected:
                self._set_size(
                    self.full_position
                )

    async def _recover(self, error):
        self.retries += 1

        if self.retries > MAX_RETRIES:
            if isinstance(error, _Retry):
                if error.status == 429:
                    raise DownloadError(
                        "The download server is rate limiting requests."
                    )

            raise DownloadError(
                "The download failed after repeated attempts."
            )

        if isinstance(error, _ReduceHeaders):
            if self.reduced_headers:
                raise DownloadError(
                    "The download server rejected the request headers."
                )

            self.reduced_headers = True

            return

        if isinstance(error, _NoRange):
            if not self.force_single:
                log.info(
                    "Switching to a single connection."
                )

                self.force_single = True
                self.connections = 1

                await self._restart_single()

                return

            if self.full_position:
                await self._restart_single()

                return

            raise DownloadError(
                "The server returned an invalid byte range."
            )

        if isinstance(
            error,
            (
                _Refresh,
                NotAFile,
            ),
        ):
            status = getattr(
                error,
                "status",
                0,
            )

            if status == 403:
                self._reduce_connections()

            if self.item.get("source") not in {
                "diskwala",
                "terabox",
            }:
                if isinstance(error, NotAFile):
                    raise error

                raise LinkExpired(
                    "The direct download URL expired."
                )

            await asyncio.sleep(
                min(
                    3,
                    self.retries,
                )
            )

            await self._refresh()

            if self.parts:
                await self._inspect()

            elif (
                self.full_position
                and not (
                    self.full_ranges
                    and self.full_etag
                )
            ):
                await self._restart_single()

            return

        if isinstance(error, _Retry):
            if error.status in {
                429,
                503,
            }:
                self._reduce_connections()

            await asyncio.sleep(
                _delay(
                    self.retries,
                    error.delay,
                )
            )

            return

        if isinstance(
            error,
            (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                asyncio.IncompleteReadError,
            ),
        ):
            if self.retries >= 3:
                self._reduce_connections()

            await asyncio.sleep(
                _delay(
                    self.retries
                )
            )

            return

        raise DownloadError(
            "The download could not be recovered."
        )

    async def _verify(self):
        if not os.path.isfile(self.dest):
            raise DownloadError(
                "The downloaded file was not created."
            )

        actual = os.path.getsize(
            self.dest
        )

        if actual <= 0:
            raise DownloadError(
                "The downloaded file is empty."
            )

        if (
            self.expected
            and actual != self.expected
        ):
            raise DownloadError(
                "The downloaded file size does not match the original."
            )

        if actual != self.progress.done:
            raise DownloadError(
                "The downloaded byte count is incomplete."
            )

        if self.parts:
            if any(
                not part.complete
                for part in self.parts
            ):
                raise DownloadError(
                    "One or more file segments were not completed."
                )

        self.progress.set_total(actual)

        return actual

    async def run(self):
        _check_url(
            self.item.get("url")
        )

        if self.expected:
            _check_disk(
                self.expected
            )
        else:
            _check_disk()

        completed = False

        self.progress.start()

        recoverable = (
            _Retry,
            _Refresh,
            _NoRange,
            _ReduceHeaders,
            NotAFile,
            aiohttp.ClientError,
            asyncio.TimeoutError,
            asyncio.IncompleteReadError,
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

                    return written

                except asyncio.CancelledError:
                    raise

                except _Changed:
                    raise

                except recoverable as error:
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

                        except recoverable as next_error:
                            pending_error = next_error

                except OSError as exc:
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
                    toolkits.remove_file(
                        self.dest
                    )


async def probe(
    session,
    url,
    headers=None,
    check_html=True,
    use_range=True,
):
    """
    Probe a direct HTTP file URL without downloading its full body.
    """

    _check_url(url)

    active_headers = _clean_headers(
        headers
    )

    attempts = 0

    ranged = bool(use_range)

    while True:
        request_headers = dict(
            active_headers
        )

        if ranged:
            request_headers["Range"] = (
                "bytes=0-0"
            )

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
                    ).split(";", 1)[0].lower()

                if response.status == 206:
                    start, end, size = _content_range(
                        response
                    )

                    if start != 0:
                        raise _NoRange()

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
                    "The download server returned an invalid response."
                ) from None

            ranged = False

        except _Refresh:
            raise LinkExpired(
                "The direct download link is unavailable."
            ) from None

        except _ReduceHeaders:
            if attempts:
                raise DownloadError(
                    "The server rejected the request headers."
                ) from None

            active_headers = _clean_headers()

            attempts += 1

        except (
            _Retry,
            aiohttp.ClientError,
            asyncio.TimeoutError,
            asyncio.IncompleteReadError,
        ) as exc:
            attempts += 1

            if attempts > MAX_RETRIES:
                raise DownloadError(
                    "The download server is temporarily unavailable."
                ) from None

            await asyncio.sleep(
                _delay(
                    attempts,
                    getattr(
                        exc,
                        "delay",
                        None,
                    ),
                )
            )


async def probe_item(url):
    """
    Preserve the direct-file item format used by handlers/resolver.py.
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
        "media": toolkits.media_type(
            name,
            content_type,
        ),
    }


async def fetch(
    item,
    dest,
    connections=16,
    progress=None,
):
    """
    Download a resolved file into dest.

    Args:
        item:
            Resolver item containing url, headers, size, name,
            source and ref.

        dest:
            Destination file path.

        connections:
            Maximum number of simultaneous ranged requests.

        progress:
            Sync or async callable receiving (done, total).

    Returns:
        Number of verified downloaded bytes.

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

    if not item.get("url"):
        raise DownloadError(
            "The download URL is missing."
        )

    if not dest:
        raise DownloadError(
            "The download destination is missing."
        )

    _check_url(
        item["url"]
    )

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

    except OSError as exc:
        toolkits.remove_file(dest)

        if exc.errno == errno.ENOSPC:
            raise DownloadError(
                "The server does not have enough free disk space."
            ) from None

        raise DownloadError(
            "The server could not save the downloaded file."
        ) from None

    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
    ):
        toolkits.remove_file(dest)

        raise DownloadError(
            "The download connection was interrupted."
        ) from None
