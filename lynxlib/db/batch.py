"""Many rows at a time: rows passed as one parameter, and a writer that saves what comes in batches.

Over a slow connection it is the number of statements that costs, not their size.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import ColumnClause, Text, bindparam, cast, column, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.selectable import TableValuedAlias

from lynxlib.core.log import get_logger

log = get_logger("db")

SAVE_ATTEMPTS = 4
MAX_WAITING = 200


def given_rows(
    columns: Iterable[ColumnClause[Any]], rows: Sequence[Mapping[str, Any]], name: str = "given"
) -> TableValuedAlias:
    """The rows as a table to select from or join, of any number, in one parameter.

    `columns` give the names and types; a value that a row lacks is NULL. A vector cannot be
    passed this way.
    """
    payload = json.dumps(rows, default=str, ensure_ascii=False)
    as_jsonb = cast(bindparam(None, payload, type_=Text), JSONB)
    typed = [column(c.name, c.type) for c in columns]
    return func.jsonb_to_recordset(as_jsonb).table_valued(*typed).render_derived(name, True)


class BatchWriter[T]:
    """Collects results as they come and saves them in batches, one batch at a time.

    So those who add never wait for the database, and one connection is enough for all of them.
    `save` stores a batch in one transaction. When it goes on failing, the batch is halved until
    the result at fault is alone; that one is logged, named in `lost` and left out.
    """

    def __init__(
        self,
        save: Callable[[Sequence[T]], Awaitable[None]],
        *,
        name: Callable[[T], str],
        size: Callable[[T], int],
        on_saved: Callable[[T], None] | None = None,
        limit: int = 1000,
        after_s: float = 3.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """A batch is saved once the sizes of its results reach `limit`, or `after_s` seconds
        after its first one came."""
        self._store = save
        self._name = name
        self._size = size
        self._on_saved = on_saved
        self._limit = limit
        self._after_s = after_s
        self._sleep = sleep
        # Bounded, so a slow database holds the work back instead of filling the memory.
        self._queue: asyncio.Queue[tuple[T] | None] = asyncio.Queue(maxsize=MAX_WAITING)
        self.lost: list[str] = []

    async def add(self, result: T) -> None:
        await self._queue.put((result,))

    async def close(self) -> None:
        """Let `run` end once it has saved what was added."""
        await self._queue.put(None)

    async def run(self) -> None:
        """Save until `close`. Run it as a task beside the work."""
        clock = asyncio.get_running_loop().time
        open_ = True
        while open_:
            batch: list[T] = []
            size = 0
            deadline: float | None = None
            while size < self._limit:
                timeout = None if deadline is None else max(0.0, deadline - clock())
                try:
                    item = await asyncio.wait_for(self._queue.get(), timeout)
                except TimeoutError:
                    break
                if item is None:
                    open_ = False
                    break
                batch.append(item[0])
                size += self._size(item[0])
                deadline = deadline or clock() + self._after_s
            if batch:
                await self._save(batch)

    async def _save(self, batch: list[T]) -> None:
        for attempt in range(SAVE_ATTEMPTS):
            try:
                await self._store(batch)
            except Exception as exc:
                cause = getattr(exc, "orig", None) or exc
                log.warning(
                    "batch.save_failed",
                    "Could not save",
                    results=len(batch),
                    attempt=attempt + 1,
                    error=f"{type(cause).__name__}: {cause}",
                )
                if not isinstance(exc, SQLAlchemyError | OSError):
                    break  # a fault in the code or the values, which waiting does not cure
                await self._sleep(2.0**attempt)
            else:
                for result in batch:
                    if self._on_saved:
                        self._on_saved(result)
                return
        if len(batch) > 1:  # one bad result must not take the others with it
            half = len(batch) // 2
            await self._save(batch[:half])
            await self._save(batch[half:])
        else:
            name = self._name(batch[0])
            self.lost.append(name)
            log.error("batch.lost", "A result was not saved", result=name)
