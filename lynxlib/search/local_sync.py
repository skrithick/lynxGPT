"""Keep a local index (`search.local`) in step with the database.

The file's `records` mirrors one table of the app, and `docs`, `cards` and `words` are made from
it: one doc for the records that repeat each other. A sync lists the ids that changed since the last
one, fetches only the rows it lacks, and makes the docs they touch again. What it still has to do is
noted in the file itself (`dirty`), so a sync that stops halfway is finished by the next. Readers
use WAL and never wait for a sync.

A rebuild writes a new file and gives it its final name when it is complete. Readers always open the
newest one (`local.current_file`). No file in use is replaced: Windows refuses that.

Needs SQLite 3.43 or later.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Any

from sqlalchemy import Table, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.core.clock import Clock
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.search.local import LocalIndex, LocalType, connect, current_file, read_meta

log = get_logger("search")

LAYOUT = "1"  # raise it when the library's tables change: every index is rebuilt
# `updated_at` is taken before the commit, so rows can appear behind what was already read.
OVERLAP = timedelta(minutes=10)
RECONCILE = timedelta(days=1)  # how often every id is compared, for rows deleted without a trace
LIST_PAGE = 20_000
FETCH_PAGE = 2_000
UNFINISHED_AFTER = timedelta(hours=6)  # a file being built that long is from a run that died
RELOAD_S = 60.0  # how often to look for a new index when something else syncs it
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# The library's columns of `records`: the app's own come after them.
_RECORD = ("id", "updated", "family", "title_key")
_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE records (
    id TEXT PRIMARY KEY, updated INTEGER, family TEXT, title_key TEXT, doc INTEGER{columns}
);
CREATE INDEX records_family ON records (family, title_key);
CREATE TABLE tags (key TEXT PRIMARY KEY, name TEXT) WITHOUT ROWID;
CREATE TABLE docs (
    id INTEGER PRIMARY KEY, key TEXT, title TEXT, title_key TEXT, family TEXT, stamp INTEGER,
    first_seen INTEGER, ready INTEGER, active INTEGER, boost REAL{facts}
);
CREATE INDEX docs_key ON docs (title_key, family);
CREATE INDEX docs_ready ON docs (ready);
CREATE TABLE cards (id INTEGER PRIMARY KEY, card TEXT);
CREATE VIRTUAL TABLE words USING fts5(
    entry, content='', contentless_delete=1, detail=none, tokenize='ascii');
CREATE VIRTUAL TABLE vocabulary USING fts5vocab(words, 'row');
CREATE TABLE dirty (
    family TEXT, title_key TEXT, PRIMARY KEY (family, title_key)) WITHOUT ROWID;
"""


@dataclass(frozen=True, slots=True)
class LocalDoc:
    """One result: what a search finds, shows and filters by.

    `family` and `title_key` are those of its records, `records` their ids and `key` the id of the
    one that speaks for all. `stamp` is what "newest" sorts by. `card` is the answer's item.
    `facts` holds every column of `LocalType.columns`; a `many` facet is a list.
    `ready` is when alerts may tell of it, None while they may not (`alerts.local`). Times are in
    seconds since 1970, in UTC.

    It is found by its title, then by `tags` and `names`, less by `context` and least by `summary`.
    `boost` is from 0 to 1: how much its place in the ranking counts.
    """

    key: str
    family: str
    title: str
    title_key: str
    stamp: int
    first_seen: int
    card: Mapping[str, Any]
    facts: Mapping[str, Any]
    records: Sequence[str]
    tags: Sequence[str] = ()
    names: str = ""
    context: str = ""
    summary: str = ""
    active: bool = True
    boost: float = 1.0
    ready: int | None = None


class LocalSource:
    """Where an index comes from. An app subclasses it.

    `table` has the columns `id` and `updated_at`, which moves with every change, `is_active`
    included. `columns` are further columns of the file's `records`. `schema` makes the app's own
    tables and indexes in the file. Raise `version` when either, or what `docs` makes, changes: the
    index is then rebuilt.
    """

    version: str
    table: Table
    columns: tuple[str, ...] = ()
    schema: str = ""

    async def fetch(self, s: AsyncSession, ids: list[str]) -> Iterable[Sequence[object]]:
        """The rows of `records` for these ids: id, `updated_at`, family, title key, `columns`.

        Records of one family with one title key may repeat each other. A family that is known
        only later is None until `settle` sets it.
        """
        raise NotImplementedError

    async def more(self, s: AsyncSession, store: LocalStore, since: datetime) -> int:
        """Mirror the app's further tables; how many rows changed. Work on the file goes through
        `store.run`."""
        return 0

    def settle(self, store: LocalStore) -> None:
        """Complete `records` before the docs are made from it."""

    def docs(self, con: sqlite3.Connection) -> Iterator[LocalDoc]:
        """The docs of every family and title key in `dirty`."""
        raise NotImplementedError

    def tidy(self, con: sqlite3.Connection) -> None:
        """Once a day: delete from the app's tables what no record uses."""


@dataclass(frozen=True)
class LocalSync:
    docs: int  # repeated records count once
    changed: int
    removed: int  # no longer in the database
    more: int  # what `LocalSource.more` counted
    rebuilt: bool
    took_s: float


async def sync_local(
    db: Database,
    path: Path,
    st: LocalType,
    source: LocalSource,
    clock: Clock,
    *,
    max_age: timedelta = timedelta(days=15),
    rebuild: bool = False,
) -> LocalSync:
    """Bring the index at `path` up to date. It is built anew when it is missing, damaged, of
    another version or older than `max_age`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    file = await asyncio.to_thread(current_file, path)
    now = clock.now()
    version = f"{LAYOUT}.{source.version}"
    if (
        not rebuild
        and file
        and await asyncio.to_thread(_can_catch_up, file, version, now - max_age)
    ):
        try:
            return await _sync(db, file, None, st, source, now)
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError):  # busy, or the disk is full
                raise
            log.warning("index.damaged", "The index is damaged; building it anew", error=str(exc))
    stamp = int(now.timestamp() * 1000)
    if file and (last := file.stem.removeprefix(f"{path.stem}-")).isdecimal():
        stamp = max(stamp, int(last) + 1)  # the newest name wins, wherever the clock stands
    building = path.with_name(f"{path.stem}-{stamp:015d}.building")
    try:
        result = await _sync(db, building, file, st, source, now)
        await asyncio.to_thread(building.replace, building.with_suffix(path.suffix))
    finally:
        await asyncio.to_thread(_clean_up, path, building, now)
    return result


@asynccontextmanager
async def serve_local(
    index: LocalIndex,
    db: Database,
    source: LocalSource,
    clock: Clock,
    *,
    every_s: float,
    max_age: timedelta = timedelta(days=15),
) -> AsyncIterator[None]:
    """Load `index` and keep it up to date meanwhile. With `every_s` 0 something else syncs the
    file, and this only loads what it finds."""
    await _refresh(index)
    task = asyncio.create_task(_keep_fresh(index, db, source, clock, every_s, max_age))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        index.close()


async def _refresh(index: LocalIndex) -> None:
    try:
        await asyncio.to_thread(index.refresh)
    except Exception as exc:  # a damaged file: the next sync builds a new one
        log.warning("index.unreadable", "Could not read the search index", error=repr(exc))


async def _keep_fresh(
    index: LocalIndex,
    db: Database,
    source: LocalSource,
    clock: Clock,
    every_s: float,
    max_age: timedelta,
) -> None:
    while True:
        if every_s > 0:
            try:
                await sync_local(db, index.path, index.st, source, clock, max_age=max_age)
            except Exception as exc:  # searches go on with what is there
                cause = getattr(exc, "orig", None) or exc
                log.warning("index.sync_failed", "Could not sync the index", error=repr(cause))
        await _refresh(index)
        await asyncio.sleep(every_s or RELOAD_S)


async def _sync(
    db: Database, file: Path, old: Path | None, st: LocalType, source: LocalSource, now: datetime
) -> LocalSync:
    started = time.monotonic()
    building = file.suffix == ".building"
    store = await asyncio.to_thread(LocalStore, file, st, source, old, building=building)
    try:
        changed, removed, more = await _pull(db, store, source, now)
        count = await store.run(store.finish, now, changed + removed + more > 0)
    finally:
        await asyncio.to_thread(store.close)
    took = round(time.monotonic() - started, 2)
    result = LocalSync(count, changed, removed, more, building, took)
    if changed or removed or more:
        log.info("index.synced", "Search index updated", **vars(result))
    return result


def _can_catch_up(file: Path, version: str, oldest: datetime) -> bool:
    try:
        con = connect(file)
        try:
            meta = read_meta(con)
        finally:
            con.close()
    except sqlite3.DatabaseError:
        return False
    if meta.get("version") != version or "synced_at" not in meta:
        return False
    return datetime.fromisoformat(meta["synced_at"]) > oldest


def _clean_up(path: Path, building: Path, now: datetime) -> None:
    """Delete what a rebuild leaves. A file still open on Windows stays until the next one."""
    keep = current_file(path)
    for f in path.parent.glob(f"{path.stem}-*"):
        left = f.name.startswith(building.name)
        if f.name.partition(".")[2].startswith("building") and not left:
            with suppress(OSError):  # perhaps another process is at work on it
                left = now.timestamp() - f.stat().st_mtime > UNFINISHED_AFTER.total_seconds()
        elif keep and not f.name.startswith(keep.name):
            left = left or ".building" not in f.name
        if left:
            with suppress(OSError):
                f.unlink()


async def _pull(
    db: Database, store: LocalStore, source: LocalSource, now: datetime
) -> tuple[int, int, int]:
    """Copy what changed; how many records, how many are gone, and what `more` counted."""
    since = store.synced - OVERLAP if store.synced else EPOCH
    changed = removed = 0
    async with db.read() as s:
        async for listed in _changed(s, source.table, since):
            changed += await _fetch(s, store, source, listed)
        if store.reconciled is None or now - store.reconciled > RECONCILE:
            if store.synced:
                listed = await _all(s, source.table)
                removed = await store.run(store.keep_only, [i for i, _ in listed])
                changed += await _fetch(s, store, source, listed)
            store.reconciled = now
        more = await source.more(s, store, since)
    return changed, removed, more


async def _changed(
    s: AsyncSession, table: Table, since: datetime
) -> AsyncIterator[list[tuple[str, datetime]]]:
    """The ids of the rows changed after a time, and when, in pages."""
    key = tuple_(table.c.updated_at, table.c.id)
    statement = select(table.c.id, table.c.updated_at).order_by(table.c.updated_at, table.c.id)
    at, last = since, ""
    while True:
        rows = await s.execute(statement.where(key > (at, last)).limit(LIST_PAGE))
        page = [(i, updated) for i, updated in rows]
        yield page
        if len(page) < LIST_PAGE:
            return
        last, at = page[-1]


async def _all(s: AsyncSession, table: Table) -> list[tuple[str, datetime]]:
    out: list[tuple[str, datetime]] = []
    statement = select(table.c.id, table.c.updated_at).order_by(table.c.id).limit(LIST_PAGE)
    while True:
        last = out[-1][0] if out else ""
        rows = await s.execute(statement.where(table.c.id > last))
        page = [(i, updated) for i, updated in rows]
        out += page
        if len(page) < LIST_PAGE:
            return out


async def _fetch(
    s: AsyncSession, store: LocalStore, source: LocalSource, listed: list[tuple[str, datetime]]
) -> int:
    wanted = await store.run(store.outdated, listed)
    for ids in batched(wanted, FETCH_PAGE):
        await store.run(store.save, list(await source.fetch(s, list(ids))))
    return len(wanted)


# --- the file -------------------------------------------------------------------------------------


def micros(at: datetime | None) -> int | None:
    """Microseconds since 1970, as `records.updated` holds a time: they compare exactly."""
    return None if at is None else (at - EPOCH) // timedelta(microseconds=1)


def marks(row: Sequence[object] | int) -> str:
    """As many "?" as there are values, for a statement."""
    return ",".join("?" * (row if isinstance(row, int) else len(row)))


class LocalStore:
    """The index as a sync writes it. Used from one thread at a time, which `run` sees to.

    `con` is the file, and `old` the one being replaced, if there is one: what is unchanged can be
    taken from there. Its tables may be of another version, or damaged.
    """

    def __init__(
        self,
        file: Path,
        st: LocalType,
        source: LocalSource,
        old: Path | None = None,
        *,
        building: bool = False,
    ) -> None:
        self._st = st
        self._source = source
        self._building = building
        self._lock = threading.Lock()
        self.old: sqlite3.Connection | None = None
        if building:
            file.touch()
        self.con = con = connect(file)
        try:
            if building:
                con.execute("PRAGMA journal_mode = OFF")
                con.execute("PRAGMA synchronous = OFF")
                con.execute("PRAGMA cache_size = -200000")
                own = "".join(f", {c}" for c in source.columns)
                facts = "".join(f", {c}" for c in st.columns)
                con.executescript(_SCHEMA.format(columns=own, facts=facts) + source.schema)
                if old:
                    with suppress(sqlite3.DatabaseError):
                        self.old = connect(old)
            else:
                con.execute("PRAGMA synchronous = NORMAL")
            meta = read_meta(con)
            synced, reconciled = meta.get("synced_at"), meta.get("reconciled_at")
            self.synced = datetime.fromisoformat(synced) if synced else None
            self.reconciled = datetime.fromisoformat(reconciled) if reconciled else None
            self._generation = int(meta.get("generation", 0))
        except BaseException:
            self.close()
            raise

    async def run[**P, T](self, work: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """Do some work on the file in a thread."""

        def locked() -> T:
            with self._lock:
                return work(*args, **kwargs)

        return await asyncio.to_thread(locked)

    def close(self) -> None:
        with self._lock:  # a cancelled sync leaves its thread behind
            for con in (self.con, self.old):
                if con:
                    con.close()

    @contextmanager
    def writing(self) -> Iterator[sqlite3.Connection]:
        """One transaction. While an index is built nothing can be undone: it is thrown away."""
        self.con.execute("BEGIN IMMEDIATE")
        try:
            yield self.con
        except BaseException:
            if self.con.in_transaction:
                self.con.execute("ROLLBACK")
            raise
        self.con.execute("COMMIT")

    def touch(self, where: str, args: Sequence[object] = ()) -> None:
        """Have the docs made again of the records that meet a condition. Within `writing`."""
        self.con.execute(
            "INSERT OR IGNORE INTO dirty SELECT family, title_key FROM records"
            f" WHERE family IS NOT NULL AND {where}",
            args,
        )

    def outdated(self, listed: list[tuple[str, datetime]]) -> list[str]:
        """Those of the ids whose record is not in the file as it was at that time."""
        out: list[str] = []
        for page in batched(listed, 10_000):
            ids = [i for i, _ in page]
            found = self.con.execute(
                f"SELECT id, updated FROM records WHERE id IN ({marks(ids)})", ids
            )
            have = dict(found)
            out += [i for i, updated in page if have.get(i) != micros(updated)]
        return out

    def keep_only(self, ids: list[str]) -> int:
        """Drop every other record; how many there were."""
        keep = set(ids)
        gone = [i for (i,) in self.con.execute("SELECT id FROM records") if i not in keep]
        with self.writing() as con:
            for page in batched(gone, 10_000):
                where = f"id IN ({marks(page)})"
                self.touch(where, page)
                con.execute(f"DELETE FROM records WHERE {where}", page)
        return len(gone)

    def save(self, rows: Sequence[Sequence[object]]) -> None:
        """Store what `LocalSource.fetch` gave."""
        columns = (*_RECORD, *self._source.columns)
        changes = ", ".join(f"{c} = excluded.{c}" for c in columns if c != "id")
        ids = [r[0] for r in rows]
        with self.writing() as con:
            self.touch(f"id IN ({marks(ids)})", ids)  # what they were
            con.executemany(
                f"INSERT INTO records ({', '.join(columns)}) VALUES ({marks(columns)})"
                f" ON CONFLICT (id) DO UPDATE SET {changes}",
                ((r[0], _updated(r[1]), *r[2:]) for r in rows),
            )
            self.touch(f"id IN ({marks(ids)})", ids)  # what they are

    def finish(self, at: datetime, changed: bool) -> int:
        """Make the docs that anything touched again, and note how far the index has come."""
        con = self.con
        with self.writing():
            self._source.settle(self)
            changed = self._make_docs() or changed
            if self.reconciled == at:  # once a day
                self._source.tidy(con)
            meta = {
                "version": f"{LAYOUT}.{self._source.version}",
                "synced_at": at.isoformat(),
                "reconciled_at": (self.reconciled or at).isoformat(),
                "generation": str(self._generation + changed),
            }
            con.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", meta.items())
        count = int(con.execute("SELECT count(*) FROM docs").fetchone()[0])
        if self._building:
            con.execute("INSERT INTO words (words) VALUES ('optimize')")
            con.execute("ANALYZE")
            con.execute("PRAGMA journal_mode = WAL")
            file = con.execute("PRAGMA database_list").fetchone()[2]
            con.close()
            with open(file, "rb+") as f:
                os.fsync(f.fileno())
        return count

    def _make_docs(self) -> bool:
        con = self.con
        next_id = con.execute("SELECT coalesce(max(id), 0) + 1 FROM docs").fetchone()[0]
        old: dict[tuple[str, str], dict[str, int]] = {}
        if not self._building:
            # CROSS JOIN: from the few touched to their docs, whatever the planner thinks.
            for family, title, doc, key in con.execute(
                "SELECT d.family, d.title_key, d.id, d.key FROM dirty x CROSS JOIN docs d"
                " ON d.title_key = x.title_key AND d.family = x.family"
            ):
                old.setdefault((family, title), {})[key] = doc
            stale = [(doc,) for docs in old.values() for doc in docs.values()]
            for table, column in (("docs", "id"), ("cards", "id"), ("words", "rowid")):
                con.executemany(f"DELETE FROM {table} WHERE {column} = ?", stale)
            # A record that no doc takes up again must not point at a number given out anew.
            con.execute(
                "UPDATE records SET doc = NULL WHERE rowid IN (SELECT r.rowid FROM dirty x"
                " CROSS JOIN records r ON r.family = x.family AND r.title_key = x.title_key)"
            )
        members: list[tuple[int, str]] = []
        tags: dict[str, str] = {}
        words = self._st.words
        for docs in batched(self._source.docs(con), 5_000):
            rows = []
            for d in docs:
                # A doc keeps its number, so that a page of results stays as it was.
                doc = old.get((d.family, d.title_key), {}).get(d.key)
                if doc is None:
                    doc, next_id = next_id, next_id + 1
                rows.append((doc, d))
                members += [(doc, i) for i in d.records]
                for tag in d.tags:
                    tags.setdefault(words.key(tag), tag)
            con.executemany(
                f"INSERT INTO docs VALUES ({marks(10 + len(self._st.columns))})",
                ((doc, *_values(d, self._st)) for doc, d in rows),
            )
            con.executemany(
                "INSERT INTO cards VALUES (?, ?)",
                ((doc, json.dumps(d.card, ensure_ascii=False)) for doc, d in rows),
            )
            con.executemany(
                "INSERT INTO words (rowid, entry) VALUES (?, ?)",
                ((doc, _entry(d, self._st)) for doc, d in rows),
            )
        con.executemany("UPDATE records SET doc = ? WHERE id = ?", members)
        con.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?)", tags.items())
        con.execute("DELETE FROM dirty")
        return bool(old or members)


def _updated(at: object) -> int | None:
    if not isinstance(at, datetime):
        raise TypeError("the second value of a fetched row is its `updated_at`")
    return micros(at)


def _values(d: LocalDoc, st: LocalType) -> tuple[object, ...]:
    if missing := [c for c in st.columns if c not in d.facts]:
        raise ValueError(f"a doc's facts lack {', '.join(missing)}")
    facts = (d.facts[c] for c in st.columns)
    return (
        d.key, d.title, d.title_key, d.family, d.stamp, d.first_seen, d.ready, d.active, d.boost,
        *("|".join(v) if isinstance(v, list | tuple) else v for v in facts),
    )  # fmt: skip


def _entry(d: LocalDoc, st: LocalType) -> str:
    """The full-text entry of a doc. A letter before each word names its field, which finds a
    field's words faster than columns do and keeps the index small."""
    tokens = st.words.tokens
    fields = (
        ("t", tokens(d.title)),
        ("s", tokens(" , ".join(d.tags))),
        ("k", [st.words.key(tag) for tag in d.tags]),
        ("o", tokens(d.names)),
        ("w", tokens(d.context)),
        ("m", tokens(d.summary)),
    )
    return " ".join(letter + w for letter, words in fields for w in dict.fromkeys(words) if w)
