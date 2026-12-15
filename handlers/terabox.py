"""
DiskwalaV1 - Terabox resolver (scaffold)

This file reserves the Terabox slot in the repository structure. The
uploaded project had no Terabox code to move, so the functions below only
define the interface that handlers/resolver.py and plugins/bsetting.py
already call. Nothing here talks to Terabox yet.

To be filled in:
    check_terabox_cookie   verify an ndus cookie against Terabox
    resolve                walk a share link and its folders into file items
    refresh_url            fetch a fresh download URL for an expired item

Until ENABLED is set to True, validate_share_url() returns False, so
Terabox links keep going through the direct-link path exactly as before.
"""

import logging

from handlers.diskwala import ResolveError


log = logging.getLogger("diskwala-terabox")

ENABLED = False

NOT_IMPLEMENTED = "Terabox support is not implemented in this build yet."

# Domains listed in the /settings help text (handlers/callback.py).
TERABOX_DOMAINS = (
    "terabox.com",
    "teraboxapp.com",
    "1024terabox.com",
    "1024tera.com",
    "terabox.app",
    "nephobox.com",
    "teraboxlink.com",
)


# ============================================================
# Cookie
# ============================================================

def parse_cookie_text(raw):
    """Return the cookie text sent to /bsetting, or None when it is empty.

    The ndus=VALUE and cookies.txt formats are not parsed yet.
    """
    text = (raw or "").strip()

    return text or None


async def check_terabox_cookie(cookie):
    """Return (ok, message). Always refuses until the check is written."""
    return False, NOT_IMPLEMENTED


# ============================================================
# URL ownership
# ============================================================

def validate_share_url(url):
    if not ENABLED:
        return False

    # Domain matching goes here once resolve() exists.
    return False


def source_of(url):
    if validate_share_url(url):
        return "terabox"

    return None


# ============================================================
# Resolve and refresh
# ============================================================

async def resolve(url):
    raise ResolveError(NOT_IMPLEMENTED)


async def refresh_url(item):
    return None
