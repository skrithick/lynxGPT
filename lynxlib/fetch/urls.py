"""URL helpers that never raise on a malformed link."""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urljoin, urlsplit

_BAD_HREF = ("javascript:", "mailto:", "tel:")


def host_of(url: str) -> str:
    """Lowercase hostname without port, or empty."""
    try:
        return urlsplit(url if "//" in url else f"//{url}").hostname or ""
    except ValueError:
        return ""


def is_allowed_host(url: str, allowed: Iterable[str]) -> bool:
    """True when the URL host is an allowed domain or a subdomain of one."""
    host = host_of(url)
    if not host:
        return False
    for entry in allowed:
        dom = host_of(entry)
        if dom and (host == dom or host.endswith(f".{dom}")):
            return True
    return False


def absolute_url(base: str, href: str | None) -> str | None:
    """Resolve href against base; None for empty, non-navigable or unreadable hrefs."""
    if not href or not href.strip():
        return None
    href = href.strip()
    if href.lower().startswith(_BAD_HREF):
        return None
    try:
        return urljoin(base, href)
    except ValueError:
        return None
