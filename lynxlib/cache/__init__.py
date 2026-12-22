"""Cached values, rate limits and counters, shared through Redis when it is configured."""

from lynxlib.cache.cache import Cache
from lynxlib.cache.settings import CacheSettings

__all__ = ["Cache", "CacheSettings"]
