"""Run blocking work a few items ahead of an async consumer."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from itertools import islice


async def prefetch[T, R](
    items: Iterable[T], fn: Callable[[T], R], *, workers: int = 6
) -> AsyncGenerator[tuple[T, asyncio.Future[R]], None]:
    """Yield `(item, future)` in input order while `fn` runs in threads for the next items.

    Each future is done, so `future.result()` returns at once with fn's value or raises its
    error. At most `workers * 2` items are taken ahead. Closing the generator early drops the
    calls that have not started; those already running finish on their own, unread.
    """
    loop = asyncio.get_running_loop()
    source = iter(items)
    pool = ThreadPoolExecutor(workers)
    window: deque[tuple[T, asyncio.Future[R]]] = deque()

    def submit(count: int) -> None:
        for item in islice(source, count):
            # In the caller's context, so what it has bound for logging follows the work.
            window.append((item, loop.run_in_executor(pool, copy_context().run, fn, item)))

    try:
        submit(workers * 2)
        while window:
            item, future = window[0]
            await asyncio.wait([future])
            window.popleft()
            future.exception()  # marks an error as seen, should the consumer never read it
            yield item, future
            submit(1)
    finally:
        for _, future in window:
            if not future.cancel():  # already done
                future.exception()
        pool.shutdown(wait=False, cancel_futures=True)
