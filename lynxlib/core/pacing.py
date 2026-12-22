"""Requests-per-minute pacing, shared by every caller of one provider or site."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable


class RateLimiter:
    """Holds calls to `rpm` units a minute on average; `rpm <= 0` disables pacing.

    A short burst goes through without waiting, so one user action made of several calls is not
    held up. Past the burst, calls are spaced evenly.
    """

    def __init__(
        self,
        rpm: int,
        burst: int = 5,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval = 60.0 / rpm if rpm > 0 else 0.0
        self._slack = (max(1, burst) - 1) * self._interval
        self._monotonic = monotonic
        self._sleep = sleep
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self, cost: int = 1) -> None:
        """Wait for a turn, then push the schedule on by `cost` units."""
        if self._interval <= 0 or cost <= 0:
            return
        async with self._lock:
            now = self._monotonic()
            wait = max(self._next, now) - now - self._slack
            self._next = max(self._next, now) + cost * self._interval
            if wait > 0:
                await self._sleep(wait)
