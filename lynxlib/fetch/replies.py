"""Reading a site's own API: checks of its replies, and its further pages."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from lynxlib.core.log import get_logger
from lynxlib.fetch.client import FetchError

log = get_logger("fetch")


def expect(data: Any, key: str, kind: type) -> Any:
    """`data[key]` of the wanted type, else `FetchError`: the reply is not the one we know."""
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, kind):
        raise FetchError(f"unexpected reply: no {kind.__name__} `{key}`")
    return value


def build[T](items: Iterable[Any], make: Callable[[Any], T | None]) -> list[T]:
    """`make` over the items, leaving out the malformed ones and those it returns None for."""
    out: list[T] = []
    for item in items:
        try:
            made = make(item)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            log.warning("fetch.bad_item", "Skipped a malformed item", error=str(exc))
            continue
        if made is not None:
            out.append(made)
    return out


async def read_pages(
    get: Callable[[int], Awaitable[tuple[list[Any], int]]], size: int, cap: int
) -> tuple[list[Any], int, bool]:
    """Read `get(offset) -> (items, total)` up to `cap`: (items, total, whether all were read)."""
    first, total = await get(0)
    rest = await asyncio.gather(*(get(o) for o in range(size, min(total, cap), size)))
    batches = [first, *(items for items, _ in rest)]
    complete = total <= cap and (total == 0 or all(batches))
    return [x for batch in batches for x in batch], total, complete
