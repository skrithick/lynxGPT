"""Polite HTTP fetching: `Fetcher` for a few sites, from threads, `AsyncFetcher` for many."""

from lynxlib.fetch.async_client import AsyncFetcher, SharedPace, read_json
from lynxlib.fetch.client import (
    BlockedError,
    DisallowedError,
    Fetcher,
    FetchError,
    HttpError,
    Response,
    UnreachableError,
)
from lynxlib.fetch.prefetch import prefetch
from lynxlib.fetch.replies import build, expect, read_pages
from lynxlib.fetch.settings import FetchSettings
from lynxlib.fetch.sitemaps import sitemap_urls
from lynxlib.fetch.urls import (
    absolute_url,
    canonical_url,
    host_of,
    is_allowed_host,
    registrable_domain,
    split_url,
)

__all__ = [
    "AsyncFetcher",
    "BlockedError",
    "DisallowedError",
    "FetchError",
    "FetchSettings",
    "Fetcher",
    "HttpError",
    "Response",
    "SharedPace",
    "UnreachableError",
    "absolute_url",
    "build",
    "canonical_url",
    "expect",
    "host_of",
    "is_allowed_host",
    "prefetch",
    "read_json",
    "read_pages",
    "registrable_domain",
    "sitemap_urls",
    "split_url",
]
