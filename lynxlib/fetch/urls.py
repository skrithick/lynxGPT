"""URL helpers. None but `canonical_url` raises on a malformed link."""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, unquote, urljoin, urlsplit, urlunsplit

if TYPE_CHECKING:
    from tldextract import TLDExtract

_BAD_HREF = ("javascript:", "mailto:", "tel:")
_TRACKING = frozenset(
    {
        "gclid", "fbclid", "msclkid", "mc_cid", "mc_eid", "_ga", "_gl", "ref", "referrer",
        "source", "src", "trk", "trackingid", "gh_src", "lever-source", "lever-origin",
    }
)  # fmt: skip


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


def split_url(url: str) -> tuple[SplitResult, str, list[str]]:
    """(parts, lowercase host, path segments); all empty for a URL that can't be read."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
    except ValueError:
        parts, host = urlsplit(""), ""
    return parts, host, [s for s in parts.path.split("/") if s]


@lru_cache(maxsize=65536)
def canonical_url(url: str) -> str:
    """One spelling of a URL: lowercase host, sorted query, no tracking parameters or fragment.

    Raises `ValueError` on a malformed one.
    """
    p = urlsplit(url.strip())
    params = [
        q
        for q in p.query.split("&")
        if q
        and not (name := unquote(q.partition("=")[0]).lower()).startswith("utm_")
        and name not in _TRACKING
    ]
    params.sort(key=lambda q: q.partition("=")[0])
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or "/", "&".join(params), ""))


@lru_cache(maxsize=1)
def _suffixes() -> TLDExtract:
    from tldextract import TLDExtract  # slow to import

    return TLDExtract(suffix_list_urls=(), cache_dir=None)  # its own copy, no download


def registrable_domain(url: str) -> str:
    """The domain a site is registered under ("acme.co.in"), or the host when it has none."""
    host = host_of(url)
    return _suffixes()(host).top_domain_under_public_suffix or host
