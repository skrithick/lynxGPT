"""Short-lived caches, rate limits and counters, on optional Redis.

Everything here is *fail-open*. With `REDIS_URL` empty, or Redis down, a read is a miss, a write
is skipped and the caller keeps working from its own source of truth. Two things carry on in this
process: rate limits, so login protection never switches off, and entries written with
`local=True`. After a Redis error the client stays away for `redis_retry_s` instead of paying a
timeout on every request.

Keys are namespaced `<prefix>:<area>:...` (prefix `lynx`), so several apps can share one Redis,
each under its own prefix.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from lynxlib.cache.settings import CacheSettings
from lynxlib.core.errors import ConfigError
from lynxlib.core.log import get_logger

log = get_logger("cache")

_STATS_KEY = "stats"
_LOCAL_LIMIT_CAP = 50_000  # in-process rate-limit counters kept before pruning old windows
_NO_ANSWER = object()  # Redis is off, down or failed; distinct from a miss


class Cache:
    """Thin, fail-open wrapper over `redis.asyncio`. Construct with `Cache.from_settings`."""

    def __init__(
        self,
        client: Any = None,
        *,
        prefix: str = "lynx",
        retry_s: float = 30.0,
        local_max: int = 1000,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._r = client
        self.prefix = prefix
        self.retry_s = retry_s
        self.local_max = local_max
        self._mono = monotonic
        self._down_until = 0.0
        self.local_stats: Counter[str] = Counter()  # this process only; Redis has the shared copy
        self._local_hits: dict[str, tuple[int, float]] = {}  # key -> (count, window's end)
        # key -> (expiry, JSON text), least recently used first
        self._local: OrderedDict[str, tuple[float, str]] = OrderedDict()

    @classmethod
    def disabled(cls) -> Cache:
        return cls(None)

    @classmethod
    def from_settings(cls, s: CacheSettings) -> Cache:
        client = None
        if s.redis_url:
            import redis.asyncio as redis

            try:
                client = redis.from_url(
                    s.redis_url,
                    socket_timeout=s.redis_timeout_s,
                    socket_connect_timeout=s.redis_timeout_s,
                    health_check_interval=30,
                    decode_responses=True,
                )
            except ValueError:
                # The parser's own message can quote part of the password.
                raise ConfigError("REDIS_URL is not a readable Redis URL") from None
        return cls(
            client, prefix=s.redis_prefix, retry_s=s.redis_retry_s, local_max=s.cache_local_max
        )

    # --- plumbing ---------------------------------------------------------------------------

    @property
    def configured(self) -> bool:
        return self._r is not None

    @property
    def available(self) -> bool:
        return self._r is not None and self._mono() >= self._down_until

    def key(self, *parts: object) -> str:
        return ":".join([self.prefix, *(str(p) for p in parts)])

    def _failed(self, op: str, exc: BaseException) -> None:
        first = self.available
        self._down_until = self._mono() + self.retry_s
        self.local_stats["redis_errors"] += 1
        if first:
            log.warning(
                "cache.down", "Redis unavailable; running without it", op=op, error=repr(exc)
            )

    async def _call(
        self, op: str, coro_fn: Callable[[], Awaitable[Any]], default: Any = None
    ) -> Any:
        if not self.available:
            return default
        try:
            return await coro_fn()
        except Exception as exc:  # never let Redis break a request
            if _is_connection_error(exc):
                self._failed(op, exc)  # unreachable: back off
            elif type(exc).__module__.startswith("redis"):
                # reachable but refused this command (e.g. not supported): no back-off
                self.local_stats["redis_errors"] += 1
                log.warning("cache.error", "Redis command failed", op=op, error=repr(exc))
            else:
                raise
        return default

    async def close(self) -> None:
        if self._r is not None:
            try:
                await self._r.aclose()
            except Exception as exc:
                log.warning("cache.close_failed", "Could not close Redis", error=repr(exc))

    # --- values -----------------------------------------------------------------------------

    async def get_json(self, key: str) -> Any:
        """The cached value, or None. Redis decides while it answers, even with a miss."""
        raw = await self._call("get", lambda: self._r.get(key), default=_NO_ANSWER)
        if raw is _NO_ANSWER:
            raw = self._local_get(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    async def set_json(self, key: str, value: Any, ttl_s: float, *, local: bool = False) -> None:
        """Cache `value` for `ttl_s` seconds.

        `local=True` also keeps a copy in this process for when Redis cannot answer. Other
        processes cannot invalidate that copy, so leave it off for data that must be.
        """
        if not local:
            self._local.pop(key, None)
        if ttl_s <= 0:
            return
        data = json.dumps(value, default=str, separators=(",", ":"))
        if local:
            self._local_set(key, data, ttl_s)
        await self._call("set", lambda: self._r.set(key, data, ex=max(1, math.ceil(ttl_s))))

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self._local.pop(key, None)
        if keys:
            await self._call("delete", lambda: self._r.delete(*keys))

    def _local_get(self, key: str) -> str | None:
        entry = self._local.get(key)
        if entry is None:
            return None
        expires, data = entry
        if self._mono() >= expires:
            del self._local[key]
            return None
        self._local.move_to_end(key)
        return data

    def _local_set(self, key: str, data: str, ttl_s: float) -> None:
        self._local[key] = (self._mono() + ttl_s, data)
        self._local.move_to_end(key)
        while self._local and len(self._local) > self.local_max:
            self._local.popitem(last=False)

    # --- counters ---------------------------------------------------------------------------

    async def count(self, name: str, by: int = 1) -> None:
        """Bump a named counter (cache hits, rate-limit blocks)."""
        self.local_stats[name] += by
        await self._call("count", lambda: self._r.hincrby(self.key(_STATS_KEY), name, by))

    async def counters(self) -> dict[str, int]:
        """Shared counters from Redis when reachable, else this process's own."""
        raw = await self._call("counters", lambda: self._r.hgetall(self.key(_STATS_KEY)))
        if raw is None:
            return dict(self.local_stats)
        return {k: int(v) for k, v in raw.items()}

    # --- rate limiting ----------------------------------------------------------------------

    async def hit(self, bucket: str, ident: str, limit: int, window_s: int) -> tuple[bool, int]:
        """Fixed-window limiter: (allowed, seconds until the window resets).

        `limit <= 0` disables the bucket. Uses Redis when reachable (shared by all server
        processes), otherwise an in-process counter, so a Redis outage never lifts the limit.
        """
        if limit <= 0 or window_s <= 0:
            return True, 0
        now = time.time()
        window = int(now // window_s)
        retry_after = max(1, math.ceil((window + 1) * window_s - now))
        key = self.key("rl", bucket, ident, window)

        async def _redis_hit() -> int:
            async with self._r.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, window_s + 1)
                n, _ = await pipe.execute()
            return int(n)

        n = await self._call("rate_limit", _redis_hit)
        if n is None:
            n = self._local_hit(key, (window + 1) * window_s)
        allowed = n <= limit
        if not allowed:
            await self.count(f"rate_limited:{bucket}")
        return allowed, retry_after

    async def used(self, bucket: str, ident: str, window_s: int) -> tuple[int, int]:
        """How many hits this window already has, without adding one: (count, retry_after).

        For limits that count only some outcomes (failed logins): check with `used`, then
        `hit` only when the outcome counts.
        """
        if window_s <= 0:
            return 0, 0
        now = time.time()
        window = int(now // window_s)
        retry_after = max(1, math.ceil((window + 1) * window_s - now))
        key = self.key("rl", bucket, ident, window)
        raw = await self._call("rate_limit", lambda: self._r.get(key), default=_NO_ANSWER)
        if raw is _NO_ANSWER:  # the in-process counter is then the source of truth
            return self._local_hits.get(key, (0, 0))[0], retry_after
        return int(raw or 0), retry_after

    def _local_hit(self, key: str, ends: float) -> int:
        n = self._local_hits.get(key, (0, 0))[0] + 1
        self._local_hits[key] = n, ends
        if len(self._local_hits) > _LOCAL_LIMIT_CAP:  # drop finished windows
            now = time.time()
            self._local_hits = {k: v for k, v in self._local_hits.items() if v[1] > now}
        return n

    # --- health -----------------------------------------------------------------------------

    async def ping(self) -> bool:
        # lambda on purpose: self._r is None when Redis is off, so it must not be touched eagerly
        return bool(await self._call("ping", lambda: self._r.ping(), default=False))  # noqa: PLW0108


def _is_connection_error(exc: BaseException) -> bool:
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    # redis.exceptions.{ConnectionError, TimeoutError, BusyLoadingError} don't subclass OSError
    names = {c.__name__ for c in type(exc).__mro__}
    return bool(names & {"ConnectionError", "TimeoutError", "BusyLoadingError"})
