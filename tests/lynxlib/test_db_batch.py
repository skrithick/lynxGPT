"""Rows as one parameter, and results saved in batches."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import DateTime, Integer, Numeric, Text, column, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import OperationalError

from lynxlib.db import Database
from lynxlib.db.batch import MAX_WAITING, SAVE_ATTEMPTS, BatchWriter, given_rows


async def test_given_rows_keep_their_types(db: Database) -> None:
    at = datetime(2026, 1, 2, 3, tzinfo=UTC)
    row = {"n": 7, "price": Decimal("12.50"), "words": ["a", 'b "c"'], "at": at}
    row |= {"extra": {"k": [1, None]}, "name": "né 日本 \\ '"}
    columns = [
        column("n", Integer),
        column("price", Numeric(14, 2)),
        column("words", ARRAY(Text)),
        column("at", DateTime(timezone=True)),
        column("extra", JSONB),
        column("name", Text),
    ]
    given = given_rows(columns, [row, {"n": 8}])
    async with db.read() as s:
        first, second = (await s.execute(select(given).order_by(given.c.n))).mappings()
    assert dict(first) == row
    assert dict(second) == {**dict.fromkeys(row), "n": 8}


class Store:
    """What `save` was given, refusing batches that hold a name in `bad`."""

    def __init__(self, bad: dict[str, Exception] | None = None) -> None:
        self.bad = bad or {}
        self.batches: list[list[str]] = []
        self.saved: list[str] = []
        self.slept: list[float] = []

    async def save(self, batch: Sequence[str]) -> None:
        self.batches.append(list(batch))
        for name in batch:
            if name in self.bad:
                raise self.bad[name]

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def writer(self, **kw: Any) -> BatchWriter[str]:
        options: dict[str, Any] = {"name": str, "size": lambda _: 1, "sleep": self.sleep, **kw}
        return BatchWriter(self.save, on_saved=self.saved.append, **options)


async def _run(writer: BatchWriter[str], names: Sequence[str]) -> None:
    async with asyncio.timeout(20):
        for name in names:
            await writer.add(name)
        await writer.close()
        await writer.run()


async def test_a_batch_ends_at_its_limit() -> None:
    store = Store()
    sizes = {"a": 1, "b": 5, "c": 1, "d": 1}
    await _run(store.writer(size=sizes.__getitem__, limit=6), "abcd")
    assert store.batches == [["a", "b"], ["c", "d"]]
    assert store.saved == list("abcd")


async def test_a_batch_does_not_wait_long_for_more() -> None:
    store = Store()
    writer = store.writer(after_s=0.05)
    running = asyncio.create_task(writer.run())
    async with asyncio.timeout(20):
        await writer.add("a")
        while not store.batches:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        await writer.add("b")
        await writer.close()
        await running
    assert store.batches == [["a"], ["b"]]


async def test_one_bad_result_does_not_take_the_others_with_it() -> None:
    store = Store({"c": OperationalError("x", {}, Exception("refused"))})
    writer = store.writer()
    await _run(writer, "abcd")
    assert (sorted(store.saved), writer.lost) == (["a", "b", "d"], ["c"])
    assert store.slept[:SAVE_ATTEMPTS] == [1.0, 2.0, 4.0, 8.0]


async def test_a_connection_that_comes_back_loses_nothing() -> None:
    store = Store({"a": OSError("gone")})

    async def sleep(_s: float) -> None:
        store.bad.clear()

    writer = store.writer(sleep=sleep)
    await _run(writer, "ab")
    assert (store.batches, writer.lost) == ([["a", "b"], ["a", "b"]], [])


async def test_a_fault_in_the_code_is_not_waited_out_and_ends_nothing() -> None:
    store = Store({"a": TypeError("boom")})
    writer = store.writer()
    await _run(writer, "ab")
    assert (store.saved, writer.lost, store.slept) == (["b"], ["a"], [])


async def test_a_slow_database_holds_the_work_back() -> None:
    writer = Store().writer()
    for n in range(MAX_WAITING):
        await writer.add(str(n))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(writer.add("one more"), 0.05)
