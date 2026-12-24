"""Polite HTTP fetching: one client for scripts, and `prefetch` to use it from async code."""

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
from lynxlib.fetch.settings import FetchSettings
from lynxlib.fetch.urls import absolute_url, host_of, is_allowed_host

__all__ = [
    "BlockedError",
    "DisallowedError",
    "FetchError",
    "FetchSettings",
    "Fetcher",
    "HttpError",
    "Response",
    "UnreachableError",
    "absolute_url",
    "host_of",
    "is_allowed_host",
    "prefetch",
]
