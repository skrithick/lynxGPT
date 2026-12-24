"""A step of a long-running process, done over and over."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from lynxlib.core.log import get_logger

log = get_logger("repeat")


async def repeat(
    name: str,
    every_s: float,
    step: Callable[[], Awaitable[bool]],
    *,
    rest_s: float,
    retry_s: float = 60.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Run `step` for ever, `every_s` seconds after it last ended.

    When it returns True it has to rest, such as at a spent quota, and `rest_s` goes by instead.
    One that raises is logged and waits `retry_s` longer.
    """
    while True:
        try:
            rest = await step()
        except Exception as exc:  # the database or network may be away for a while
            log.error("repeat.failed", "A repeated step failed", step=name, error=repr(exc))
            rest = False
            await sleep(retry_s)
        await sleep(rest_s if rest else every_s)
