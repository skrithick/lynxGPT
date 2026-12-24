"""Reading a sitemap file."""

from __future__ import annotations

import re
import zlib

MAX_URLS = 50_000  # what the sitemap protocol allows in one file


def sitemap_urls(body: bytes, *, max_bytes: int) -> tuple[list[str], bool]:
    """The addresses in a sitemap, and whether they are further sitemaps.

    A gzipped one is unpacked up to `max_bytes`; a broken one has no addresses.
    """
    if body[:2] == b"\x1f\x8b":
        try:
            body = zlib.decompressobj(31).decompress(body, max_bytes)  # bounded, unlike `gzip`
        except zlib.error:
            return [], False
    xml = body.decode("utf-8", "replace")
    found = re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", xml)
    urls = [url.replace("&amp;", "&") for url in found[:MAX_URLS]]
    return urls, "<sitemapindex" in xml[:5_000]
