"""The sync of a local index: what is fetched, merged, removed and rebuilt."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from example import Listing
from local_example import LOCAL, NOW, ListingSource, build, record
from sqlalchemy import delete, insert, update

from lynxlib.core.clock import FixedClock
from lynxlib.db import Database
from lynxlib.registry.models import Site
from lynxlib.search.local import LocalIndex, current_file, doc_of, search
from lynxlib.search.local_sync import (
    LocalStore,
    LocalSync,
    serve_local,
    sync_local,
)


@dataclass
class Shelf:
    """An index of the database's listings, and what a test does with it."""

    db: Database
    path: Path
    clock: FixedClock = field(default_factory=lambda: FixedClock(NOW))
    source: ListingSource = field(default_factory=ListingSource)

    def __post_init__(self) -> None:
        self.index = LocalIndex(self.path, LOCAL, self.clock)

    async def sync(self, **how: Any) -> LocalSync:
        return await sync_local(self.db, self.path, LOCAL, self.source, self.clock, **how)

    async def items(self, **filters: Any) -> list[dict[str, Any]]:
        await self.sync()
        self.index.refresh()
        return search(self.index, "", filters, limit=100).items

    async def ids(self, **filters: Any) -> set[str]:
        return {i["id"] for i in await self.items(**filters)}

    async def write(self, *statements: Any) -> None:
        async with self.db.session() as s, s.begin():
            for statement in statements:
                await s.execute(statement)


@pytest.fixture
async def shelf(db: Database, tmp_path: Path) -> AsyncIterator[Shelf]:
    shelf = Shelf(db, tmp_path / "goods.sqlite")
    site = {"id": 1, "slug": "acme", "name": "Acme", "url": "https://acme.example"}
    await shelf.write(insert(Site).values(**site))
    yield shelf
    shelf.index.close()


def row(id: str, title: str = "Mountain Bike", **over: Any) -> Any:
    at = NOW - timedelta(hours=3)
    values = {"id": id, "site_id": 1, "title": title, "company": "Acme", "location": "York",
              "description": "Blue", "content_hash": "x", "first_seen_at": at, "last_seen_at": at,
              "updated_at": at}  # fmt: skip
    return insert(Listing).values(**values | over)


def changed(id: str, at: datetime = NOW, **values: Any) -> Any:
    return update(Listing).where(Listing.id == id).values(updated_at=at, **values)


async def test_repeats_become_one_result(shelf: Shelf) -> None:
    later = NOW - timedelta(hours=1)
    await shelf.write(
        row("a"),
        row("b", "MOUNTAIN BIKE (Leeds)", location="Leeds", posted_at=later),
        row("other-text", description="Red"),
        row("other-shop", company="Zeta"),
    )
    found = {i["id"]: i for i in await shelf.items()}
    assert set(found) == {"b", "other-text", "other-shop"}
    assert (found["b"]["copies"], found["b"]["cities"]) == (2, ["York", "Leeds"])
    with shelf.index.use() as view:  # either of them leads to it
        assert doc_of(view, "a") == doc_of(view, "b") != doc_of(view, "other-text")
    # One of them goes: the other stays, and what is gone is still found by who asks for it.
    await shelf.write(changed("b", is_active=False, removed_at=NOW))
    found = {i["id"]: i for i in await shelf.items()}
    assert (found["a"]["copies"], found["a"]["cities"]) == (1, ["York"])
    await shelf.write(changed("a", is_active=False, removed_at=NOW))
    assert await shelf.ids() == {"other-text", "other-shop"}
    assert await shelf.ids(include_inactive=True) == {"b", "other-text", "other-shop"}
    await shelf.write(changed("a", NOW + timedelta(seconds=1), is_active=True, removed_at=None))
    assert await shelf.ids() == {"a", "other-text", "other-shop"}


async def test_a_sync_fetches_only_what_changed(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await shelf.write(row("a"), row("b", "Lamp"))
    first = await shelf.sync()
    assert (first.docs, first.changed, first.rebuilt) == (2, 2, True)
    shelf.index.refresh()
    version = shelf.index.version
    again = await shelf.sync()
    assert (again.changed, again.removed, again.rebuilt) == (0, 0, False)
    assert not shelf.index.refresh()  # nothing new, so nothing is loaded
    # Written a little before the last sync but committed after it: the overlap finds it.
    await shelf.write(row("c", "Table", updated_at=NOW - timedelta(minutes=5)))
    fetched: list[str] = []
    fetch = shelf.source.fetch

    async def spy(s: Any, ids: list[str]) -> Any:
        fetched.extend(ids)
        return await fetch(s, ids)

    monkeypatch.setattr(shelf.source, "fetch", spy)
    third = await shelf.sync()
    assert (third.docs, third.changed, fetched) == (3, 1, ["c"])
    assert shelf.index.refresh()
    assert shelf.index.version != version


async def test_ids_are_listed_in_pages(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lynxlib.search.local_sync.LIST_PAGE", 2)
    monkeypatch.setattr("lynxlib.search.local_sync.FETCH_PAGE", 2)
    names = [f"n{n}" for n in range(5)]  # all changed at the same moment
    await shelf.write(*(row(n, f"Lamp {n}") for n in names))
    assert await shelf.ids() == set(names)
    shelf.clock.advance(days=2)
    assert (await shelf.sync()).removed == 0


async def test_a_row_deleted_without_a_trace_goes_within_a_day(shelf: Shelf) -> None:
    await shelf.write(row("a"), row("b", "Lamp"))
    await shelf.sync()
    await shelf.write(delete(Listing).where(Listing.id == "b"))
    assert await shelf.ids() == {"a", "b"}
    shelf.clock.advance(days=1, seconds=1)
    done = await shelf.sync()
    assert (done.removed, done.docs, done.rebuilt) == (1, 1, False)


async def test_a_result_that_vanished_leads_nowhere(shelf: Shelf) -> None:
    """Its number is free again, and must not lead to the next result that gets it."""
    await shelf.write(row("a"), row("z", "Table"))
    await shelf.items()
    with shelf.index.use() as view:
        last = max(("a", "z"), key=lambda i: doc_of(view, i) or 0)
    await shelf.write(changed(last, title="hidden"))  # the source makes no doc of it
    await shelf.items()
    await shelf.write(row("new", "Lamp", updated_at=NOW))
    await shelf.items()
    with shelf.index.use() as view:
        assert doc_of(view, "new")
        assert doc_of(view, last) is None


async def test_a_rebuild_replaces_the_file_while_it_is_read(shelf: Shelf) -> None:
    await shelf.write(row("a"))
    await shelf.sync()
    shelf.index.refresh()
    old = current_file(shelf.path)
    assert old
    with shelf.index.use() as view:
        # The clock has not moved, yet the new file's name is the newer.
        assert (await shelf.sync(rebuild=True)).rebuilt
        assert current_file(shelf.path) != old
        assert shelf.index.refresh()
        assert view.con.execute("SELECT count(*) FROM docs").fetchone() == (1,)
    await shelf.sync(rebuild=True)
    assert old.stem not in {f.name.partition(".")[0] for f in shelf.path.parent.iterdir()}


@pytest.mark.parametrize("damage", ["garbage", "version", "age", "tables"])
async def test_an_unusable_index_is_built_anew(shelf: Shelf, damage: str) -> None:
    await shelf.write(row("a"))
    await shelf.sync()
    file = current_file(shelf.path)
    assert file
    if damage == "garbage":
        file.write_bytes(b"not a database" * 1000)
    elif damage == "version":
        shelf.source.version = "2"
    elif damage == "age":
        shelf.clock.advance(days=16)
    else:
        con = sqlite3.connect(file)
        con.execute("DROP TABLE meta")
        con.commit()
        con.close()
    assert (await shelf.sync()).rebuilt
    assert await shelf.ids() == {"a"}


async def test_a_failed_sync_is_made_good_by_the_next(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await shelf.write(row("a"))
    await shelf.sync()
    before = current_file(shelf.path)

    def fail(*_: object) -> int:
        raise RuntimeError("stopped")

    with monkeypatch.context() as m:
        m.setattr(LocalStore, "finish", fail)
        with pytest.raises(RuntimeError, match="stopped"):
            await shelf.sync(rebuild=True)
        await shelf.write(row("b", "Lamp", updated_at=NOW))
        with pytest.raises(RuntimeError, match="stopped"):
            await shelf.sync()
    assert current_file(shelf.path) == before
    assert not list(shelf.path.parent.glob("*.building*"))
    # What the stopped sync had already copied is still made into a result.
    assert await shelf.ids() == {"a", "b"}


async def test_the_sources_own_tables(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    """`more` mirrors them, `settle` completes the records from them, `tidy` runs once a day and
    the file being replaced can be read."""
    seen: list[str] = []

    class Shops(ListingSource):
        schema = "CREATE TABLE shops (name TEXT);"

        async def fetch(self, s: Any, ids: list[str]) -> Any:
            return [(r[0], r[1], None, *r[3:]) for r in await super().fetch(s, ids)]

        async def more(self, s: Any, store: LocalStore, since: datetime) -> int:
            def work() -> int:
                if store.old:
                    seen.append("old")
                with store.writing() as con:
                    return con.execute("INSERT INTO shops VALUES ('acme')").rowcount

            return await store.run(work)

        def settle(self, store: LocalStore) -> None:
            (name,) = store.con.execute("SELECT name FROM shops").fetchone()
            store.con.execute("UPDATE records SET family = ? WHERE family IS NULL", (name,))
            store.touch("family = ?", (name,))

        def tidy(self, con: sqlite3.Connection) -> None:
            seen.append("tidy")

    shelf.source = Shops()
    await shelf.write(row("a"))
    done = await shelf.sync()
    assert (done.docs, done.more, seen) == (1, 1, ["tidy"])
    shelf.clock.advance(minutes=1)
    await shelf.sync()
    assert seen == ["tidy"]
    await shelf.sync(rebuild=True)
    assert seen == ["tidy", "old", "tidy"]


async def test_serving_keeps_the_index_fresh(shelf: Shelf) -> None:
    async def until(ids: set[str]) -> None:
        async with asyncio.timeout(10):
            while True:
                try:
                    items = search(shelf.index, "", {}, limit=10).items
                except Exception:  # it is being built
                    items = []
                if {i["id"] for i in items} == ids:
                    return
                await asyncio.sleep(0.02)

    await shelf.write(row("a"))
    async with serve_local(shelf.index, shelf.db, shelf.source, shelf.clock, every_s=0.05):
        await until({"a"})
        await shelf.write(row("b", "Lamp", updated_at=NOW))
        await until({"a", "b"})
    assert shelf.index.version == "none"


async def test_serving_goes_on_while_the_database_is_down(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await shelf.write(row("a"))
    await shelf.sync()

    def down() -> Any:
        raise OSError("no route to the database")

    monkeypatch.setattr(shelf.db, "read", down)
    async with serve_local(shelf.index, shelf.db, shelf.source, shelf.clock, every_s=0.01):
        await asyncio.sleep(0.1)
        assert search(shelf.index, "", {}, limit=10).total == 1
    assert "index.sync_failed" in {r.lynx[1] for r in caplog.records if hasattr(r, "lynx")}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[LocalStore]:
    building = tmp_path / "goods-1.building"
    store = LocalStore(building, LOCAL, ListingSource(), building=True)
    yield store
    store.close()


def test_a_source_that_gives_the_wrong_things(
    store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(TypeError, match="updated_at"):
        store.save([("a", "yesterday", *record("a", "Lamp")[2:])])
    store.save([record("a", "Lamp")])
    from dataclasses import replace

    docs = ListingSource.docs
    monkeypatch.setattr(
        ListingSource, "docs", lambda self, con: (replace(d, facts={}) for d in docs(self, con))
    )
    with pytest.raises(ValueError, match="facts lack shop, city"):
        store.finish(NOW, changed=True)


async def test_a_search_goes_on_during_a_refresh(tmp_path: Path) -> None:
    index = build(tmp_path / "goods.sqlite", [record("a", "Lamp")])
    try:
        found = await asyncio.gather(
            *(asyncio.to_thread(lambda: search(index, "lamp", {}, limit=5).total)
              for _ in range(20)),
            *(asyncio.to_thread(index.refresh) for _ in range(5)),
        )  # fmt: skip
        assert set(found[:20]) == {1}
    finally:
        index.close()
