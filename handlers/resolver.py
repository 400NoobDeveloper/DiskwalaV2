"""
DiskwalaV1 - Resolver router

This module only decides which source a link belongs to and hands the
work to the right module:

    handlers/diskwala.py   Diskwala links (all of the former resolver code)
    handlers/terabox.py    Terabox links and the Terabox cookie check
    direct                 any other http(s) link, probed by handlers/download.py

The public names used by the rest of the bot are unchanged:

    source_of(url)         -> "diskwala" | "terabox" | None
    resolve(url)           -> list of file items
    refresh_url(item)      -> refreshed item or None
    ResolveError           raised by every source module
    parse_cookie_text      Terabox cookie helpers used by /bsetting
    check_terabox_cookie
"""

from handlers import diskwala, terabox
from handlers.diskwala import ResolveError
from handlers.terabox import check_terabox_cookie, parse_cookie_text


# Order matters: the first module that claims a URL wins.
_SOURCES = (
    ("diskwala", diskwala),
    ("terabox", terabox),
)

_MODULES = dict(_SOURCES)


def source_of(url):
    """Name of the source module that owns this URL, or None for direct links."""
    for name, module in _SOURCES:
        if module.source_of(url):
            return name

    return None


async def resolve(url):
    """Resolve a share link into a list of file items."""
    source = source_of(url)

    if source is not None:
        return await _MODULES[source].resolve(url)

    # Direct link: no share page to walk, just probe the file itself.
    from handlers import download

    return [await download.probe_item(url)]


async def refresh_url(item):
    """Ask the module that built this item for a fresh download URL."""
    if not isinstance(item, dict):
        return None

    # Items always carry the name of the module that built them. Items
    # without a tag (for example direct links) were handled by the
    # Diskwala refresh before the split, so they still go there.
    module = _MODULES.get(item.get("source"), diskwala)

    return await module.refresh_url(item)
