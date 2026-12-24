"""Work on many items at once, in lanes, so that a slow kind of item never holds up the rest."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Self


class Lanes[T, R]:
    """Items queue in a named lane, and each lane has a few workers of its own.

    At most `parallel` items are in `work` at a time, over all lanes. `done` takes each result
    without counting against that. Leaving the `async with` block stops what is still at work.
    """

    def __init__(
        self,
        work: Callable[[T], Awaitable[R]],
        done: Callable[[R], Awaitable[None]],
        *,
        parallel: int,
    ) -> None:
        self._work = work
        self._done = done
        self._slots = asyncio.Semaphore(parallel)
        self._lanes: dict[str, asyncio.Queue[T]] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._failure: Exception | None = None

    def put(self, lane: str, item: T, *, workers: int) -> None:
        """Queue an item. The first one of a lane opens it, with that many workers."""
        if lane not in self._lanes:
            queue = self._lanes[lane] = asyncio.Queue()
            self._workers += [asyncio.create_task(self._run(queue)) for _ in range(workers)]
        self._lanes[lane].put_nowait(item)

    async def has_room(self) -> None:
        """Wait until the queued items cannot use every slot, so that more of them would help."""
        async with self._slots:
            pass

    async def join(self) -> None:
        """Wait for every queued item. If one failed, the others are done first, then it raises."""
        for queue in list(self._lanes.values()):
            await queue.join()
        if self._failure:
            raise self._failure

    async def _run(self, queue: asyncio.Queue[T]) -> None:
        while True:
            item = await queue.get()
            try:
                async with self._slots:
                    result = await self._work(item)
                await self._done(result)
            except Exception as exc:  # the lane keeps its worker, or `join` would never return
                self._failure = self._failure or exc
            finally:
                queue.task_done()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        _type: type[BaseException] | None,
        _exc: BaseException | None,
        _trace: TracebackType | None,
    ) -> None:
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
