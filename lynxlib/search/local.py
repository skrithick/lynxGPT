"""Search over a local index: what a query means, which records match and which come first.

For records in the ten thousands that are searched far more often than they change, on a server
whose database is some way off or small. The index is one SQLite file, written by
`search.local_sync` from the app's tables. For every version of it a `Snapshot` keeps sets of
results in memory, as Python integers with one bit a result, newest first. Filters, words and facet
counts are then `&`, `|` and `bit_count` over 150,000 results, at a few microseconds each. SQLite's
full-text index gives the set of a word, and the cards of the page shown.

A result ("doc") stands for every record that repeats it. What it is, how it is filtered and which
words are particular to its subject the app says with a `LocalType`.

How results are ranked (`_rank`), for those that have every word of the query:
    text     BM25 with one occurrence a word: the rarer the word the more it counts (idf), times
             the weight of the best field it is in (`FIELD_WEIGHTS`), less for a long title
    x exact  `EXACT_TITLE` when the title is the query, `PHRASE` when it holds it word for word
    x age    from 1 down to `OLDEST` with `FADE_DAYS`
    x boost  what the app gave the doc
    x repeat each further result of one `spread` value counts `REPEAT` less, to `REPEAT_FLOOR` at
             most
SQLite's own bm25() reads every match (35 ms for a word that 37,000 of 150,000 have), so only
`WINDOW` candidates are scored: exact titles, then titles with every word, then the rest, the newest
of each first. What follows them keeps that same order, so paging is stable.
With fewer than `ENOUGH` hits, results that lack a word are added after them, the commonest word
first, and then those outside a facet value that the query named, such as its city.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from heapq import nlargest
from itertools import chain, combinations, compress, islice
from pathlib import Path
from typing import Any, NamedTuple

from lynxlib.core.clock import Clock
from lynxlib.core.errors import ServiceUnavailable, ValidationFailed
from lynxlib.documents.text import fold
from lynxlib.search.filters import FilterSet, LocalClause
from lynxlib.search.queries import MAX_QUERY_CHARS
from lynxlib.search.words import Phrase, Vocabulary, distance, one_edit

# title; tags and names; context; summary (see `local_sync.LocalDoc`)
FIELD_WEIGHTS = (1.0, 0.5, 0.3, 0.15)
EXACT_TITLE = 1.35
PHRASE = 1.12
OLDEST = 0.78
FADE_DAYS = 30.0
REPEAT = 0.07
REPEAT_FLOOR = 0.6
WINDOW = 300
WINDOW_PER_VALUE = 12  # of `spread`
ENOUGH = 5
FACET_SIZE = 12
MAX_CONCEPTS = 8
CACHED_WORDS = 512  # sets of 75 KB at 150,000 docs
COMMON_WORDS = 60  # read ahead for every snapshot: up to 20 ms each
BROAD = 15_000  # docs found, from which `spread` is counted by value
BIG_VALUES = 300  # of `spread`, whose sets are kept for counting

DOC_COLUMNS = ("id", "key", "title", "title_key", "family", "stamp", "first_seen", "ready",
               "active", "boost")  # fmt: skip
_CODE = re.compile(r"[a-z]*\d{4,}[a-z]*")
_LIVE = "include_inactive"  # the filter that is on unless the search says otherwise


# --- what the app says ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Facet:
    """A column of the docs whose values are counted beside the results.

    `many`: a doc can have several values. `aliases` are other spellings of the values, in lower
    case without accents: a query that holds one is filtered by the value, which gives way when too
    few results match; suggestions and title keys know them too. `wide` are the aliases that mean
    several values in a query.
    """

    column: str
    many: bool = False
    aliases: Mapping[str, str] = field(default_factory=dict)
    wide: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class LocalType:
    """How one kind of record is searched in a local index.

    Every filter needs `FilterDef.local`. A filter that a query can set (`Vocabulary.meant`,
    `Vocabulary.numbers`, and a facet with aliases, under its column's name) must be among them.

    `spread` is the text column whose values should not crowd each other out at the top, such as
    the organisation. It is counted as a facet too, and a filter of its name turns the spreading
    off. `tags` is what a tag of a doc is called in suggestions. `groups` are further columns whose
    values' sets are kept for the app's own filters (`Snapshot.values`), `ranked` number columns
    kept in order (`Snapshot.at_least`). `sorts` names further orders by the number column that
    each sorts by, highest first.
    """

    filters: FilterSet
    words: Vocabulary
    facets: tuple[Facet, ...]
    spread: str
    tags: str
    groups: tuple[str, ...] = ()
    ranked: tuple[str, ...] = ()
    sorts: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if bad := [c for c in self.columns if not c.isidentifier() or c in DOC_COLUMNS]:
            raise ValueError(f"not names for columns of a doc: {', '.join(bad)}")
        if taken := sorted(set(self.sorts) & {"relevance", "newest"}):
            raise ValueError(f"sorts that are built in: {', '.join(taken)}")
        usable = {f.name for f in self.filters.filters if f.local is not None}
        if missing := [f.name for f in self.filters.filters if f.name not in {*usable, _LIVE}]:
            raise ValueError(f"filters without a local clause: {', '.join(missing)}")
        read = {name for name, _ in self.words.meant.values()}
        read |= {name for _, name in self.words.numbers}
        read |= {f.column for f in self.facets if f.aliases}
        if unknown := sorted(read - usable):
            raise ValueError(f"a query would set filters that do not exist: {', '.join(unknown)}")

    @cached_property
    def lists(self) -> frozenset[str]:
        """The filters that take several values."""
        return frozenset(f.name for f in self.filters.filters if f.kind in ("names", "str_list"))

    @property
    def columns(self) -> tuple[str, ...]:
        """The app's own columns of a doc, which `local_sync.LocalDoc.facts` fills."""
        facets = (f.column for f in self.facets)
        return tuple(
            dict.fromkeys((self.spread, *facets, *self.groups, *self.ranked, *self.sorts.values()))
        )

    def title_key(self, title: str) -> str:
        """What makes two titles the same: no facet's alias, no reference number, no
        punctuation."""
        words = self.words.tokens(title)
        aliases = [f.aliases for f in self.facets if f.aliases]
        kept: list[str] = []
        i = 0
        while i < len(words):
            size = next(
                (s for s in (3, 2, 1) for a in aliases if " ".join(words[i : i + s]) in a), 0
            )
            if not size and not _CODE.fullmatch(words[i]):
                kept.append(words[i])
            i += size or 1
        return " ".join(kept or words)


@dataclass
class LocalPage:
    items: list[dict[str, Any]]  # the cards
    total: int
    limit: int
    offset: int
    took_ms: float
    corrected: str | None  # the query as it was understood, if it held slips
    facets: dict[str, list[tuple[str, int]]] | None  # None after the first page


# --- clauses for `FilterDef.local` ----------------------------------------------------------------


def one_of(column: str, canonical: Callable[[str], str | None] | None = None) -> LocalClause:
    """The facet has any of the values, ignoring case. `canonical` gives the value that a spelling
    stands for, or None if it knows none."""

    def clause(values: list[str], view: View) -> int:
        known = view.index.folded[column]
        names = ((canonical(v) if canonical else None) or v for v in values)
        return _any_of(known.get(name.casefold(), 0) for name in names)

    return clause


def name_contains(values: list[str], view: View) -> int:
    """The `spread` value contains any of these texts, ignoring case and accents."""
    return _any_of(view.index.named(v) for v in values)


def has_tags(values: list[str], view: View) -> int:
    """The doc has every one of the tags."""
    found = view.index.full
    for value in values:
        found &= view.tagged(value)
    return found


def since(value: datetime, view: View) -> int:
    """The doc's `stamp` is that time or later."""
    return view.index.since(value.timestamp())


def at_least(column: str) -> LocalClause:
    """The `ranked` column is the value or more."""
    return lambda value, view: view.index.at_least(column, value)


# --- the index in memory --------------------------------------------------------------------------


def current_file(path: Path) -> Path | None:
    """The newest finished index beside `path`: a rebuild makes a new file, never replaces one."""
    files = path.parent.glob(f"{path.stem}-*{path.suffix}")
    return max(files, key=lambda f: f.name, default=None)


def connect(file: Path) -> sqlite3.Connection:
    con = sqlite3.connect(
        f"{file.resolve().as_uri()}?mode=rw", uri=True, check_same_thread=False, timeout=30
    )
    con.isolation_level = None  # transactions are explicit
    con.execute("PRAGMA mmap_size = 1073741824")
    con.execute("PRAGMA temp_store = MEMORY")
    return con


class _Pool:
    """Connections to one index file, each used by one thread at a time."""

    def __init__(self, file: Path) -> None:
        self.file = file
        self._idle: list[sqlite3.Connection] = []
        self._closed = False

    def take(self) -> sqlite3.Connection:
        if self._idle:
            return self._idle.pop()
        con = connect(self.file)
        con.execute("PRAGMA query_only = 1")
        return con

    def give(self, con: sqlite3.Connection) -> None:
        if self._closed:
            con.close()
        else:
            self._idle.append(con)

    def close(self) -> None:
        self._closed = True
        while self._idle:
            self._idle.pop().close()


class Word(NamedTuple):
    """The docs that have a word in the title; there, in tags or names; also in the context;
    anywhere."""

    title: int
    strong: int
    weak: int
    any: int


class Snapshot:
    """One version of the index. Position 0 is the newest doc and the highest bit of every set."""

    def __init__(
        self,
        st: LocalType,
        con: sqlite3.Connection,
        pool: _Pool,
        generation: int,
        warm: Iterable[str] = (),
    ) -> None:
        self.st = st
        self.pool = pool
        self.generation = generation
        columns = ("id", "stamp", "title_key", "boost", "active", *st.columns)
        rows = con.execute(
            f"SELECT {', '.join(columns)} FROM docs ORDER BY stamp DESC, id"
        ).fetchall()
        at = {name: i for i, name in enumerate(columns)}
        self.n = len(rows)
        self.full = (1 << self.n) - 1
        self.ids = array("q", [r[0] for r in rows])
        self.stamps = array("q", [r[1] for r in rows])
        self._pos = array("i", [-1]) * (max(self.ids, default=0) + 1)
        for p, doc in enumerate(self.ids):
            self._pos[doc] = p
        self.titles = [r[2] for r in rows]
        self.boosts = [r[3] for r in rows]
        self.live = self.bits([p for p, r in enumerate(rows) if r[4]])
        names: dict[str, int] = {}
        spread = at[st.spread]
        self.spread = [names.setdefault(r[spread], len(names)) for r in rows]
        self.spread_names = list(names)
        self._ranked: dict[str, tuple[list[float], list[int]]] = {}
        for name in dict.fromkeys((*st.ranked, *st.sorts.values())):
            col = at[name]
            pairs = sorted((-r[col], p) for p, r in enumerate(rows) if r[col] is not None)
            self._ranked[name] = ([v for v, _ in pairs], [p for _, p in pairs])
        self.facets = {f.column: self._group(rows, at[f.column], many=f.many) for f in st.facets}
        self.folded = {name: _folded(values) for name, values in self.facets.items()}
        self._groups = {name: self._group(rows, at[name]) for name in st.groups}
        members: dict[int, list[int]] = {}
        for p, c in enumerate(self.spread):
            members.setdefault(c, []).append(p)
        sizes = sorted(members, key=lambda c: (-len(members[c]), c))
        self.big = {self.spread_names[c]: self.bits(members[c]) for c in sizes[:BIG_VALUES]}
        self.next_size = len(members[sizes[BIG_VALUES]]) if len(sizes) > BIG_VALUES else 0
        self._words: dict[str, Word] = {}
        self._spelled: dict[str, str] = {}
        self._sets: dict[tuple[str, object], int] = {}
        self._lock = threading.Lock()
        self._read_vocabulary(con)
        often = {w: self._indexed.get("t" + w, 0) + self._indexed.get("s" + w, 0) for w in self.df}
        for word in (*warm, *nlargest(COMMON_WORDS, often, key=lambda w: (often[w], w))):
            self.word(con, word)

    def bits(self, positions: Sequence[int]) -> int:
        """The set of the docs at these positions."""
        if len(positions) < 20:
            return _any_of(1 << (self.n - 1 - p) for p in positions)
        flags = bytearray(b"0") * self.n
        for p in positions:
            flags[p] = 49
        return int(flags, 2)

    def _group(
        self, rows: list[tuple[Any, ...]], col: int, *, many: bool = False
    ) -> dict[Any, int]:
        """The set of every value, the largest first."""
        found: dict[Any, list[int]] = {}
        for p, row in enumerate(rows):
            if (value := row[col]) is None or value == "":
                continue
            for v in value.split("|") if many else (value,):
                found.setdefault(v, []).append(p)
        ordered = sorted(found.items(), key=lambda kv: (-len(kv[1]), str(kv[0])))
        return {v: self.bits(positions) for v, positions in ordered}

    def searched(self, most: int = 150) -> list[str]:
        """The words asked for last, for the next snapshot to read ahead."""
        with self._lock:
            return list(self._words)[-most:]

    def bit(self, doc: int) -> int:
        """The set of one doc, empty if it is newer than this."""
        p = self._pos[doc] if doc < len(self._pos) else -1
        return 1 << (self.n - 1 - p) if p >= 0 else 0

    def positions(self, found: int) -> Iterator[int]:
        """The positions in a set, newest first."""
        flags = format(found, f"0{self.n}b") if self.n else ""
        p = flags.find("1")
        while p >= 0:
            yield p
            p = flags.find("1", p + 1)

    def newest(self, count: int) -> int:
        return ((1 << count) - 1) << (self.n - count)

    def since(self, stamp: float) -> int:
        """The docs with this `stamp`, in seconds, or a later one."""
        return self.newest(bisect_left(self.stamps, -stamp + 1e-6, key=lambda s: -s))

    def values(self, column: str) -> dict[Any, int]:
        """The set of every value that a facet or one of `LocalType.groups` has."""
        return self.facets.get(column) or self._groups.get(column, {})

    def at_least(self, column: str, least: float) -> int:
        """The docs whose `ranked` column is this or more."""

        def make() -> int:
            values, positions = self._ranked[column]
            return self.bits(positions[: bisect_right(values, -least)])

        return self.cached("at_least:" + column, least, make)

    def highest(self, column: str) -> list[int]:
        """The positions of the docs with a value in a `ranked` column, the highest first."""
        return self._ranked[column][1]

    def named(self, text: str) -> int:
        """The docs whose `spread` value contains this text."""

        def make() -> int:
            low = fold(text)
            wanted = {i for i, full in enumerate(self.spread_names) if low in fold(full)}
            return self.bits([p for p, c in enumerate(self.spread) if c in wanted]) if wanted else 0

        return self.cached("named", text.casefold(), make)

    def cached(self, kind: str, key: object, make: Callable[[], int]) -> int:
        """A set that takes a while to find, kept for the next request."""
        found = self._sets.get((kind, key))
        if found is None:
            found = make()
            with self._lock:
                if len(self._sets) >= 200:
                    self._sets.pop(next(iter(self._sets)))
                self._sets[kind, key] = found
        return found

    def docs(self, con: sqlite3.Connection, sql: str, *args: object) -> int:
        """The set of the docs a statement gives as `d`; those newer than this are skipped.

        One row holding all of them: Python takes its lock back for every row it reads, and waits
        up to 5 ms for it while another thread loads a new snapshot."""
        found = con.execute(f"SELECT json_group_array(d) FROM ({sql})", args).fetchone()[0]
        pos, top = self._pos, len(self._pos)
        docs = json.loads(found)
        return self.bits([p for d in docs if d is not None and d < top and (p := pos[d]) >= 0])

    def match(self, con: sqlite3.Connection, *words: str) -> int:
        words = tuple(w for w in words if w in self._indexed)
        if not words:
            return 0
        sql = "SELECT rowid AS d FROM words WHERE words MATCH ?"
        return self.docs(con, sql, " OR ".join(f'"{w}"' for w in words))

    def word(self, con: sqlite3.Connection, word: str) -> Word:
        found = self._words.get(word)
        if found is None:
            title = self.match(con, "t" + word)
            strong = title | self.match(con, "s" + word, "k" + word, "o" + word)
            weak = strong | self.match(con, "w" + word)
            found = Word(title, strong, weak, weak | self.match(con, "m" + word))
            with self._lock:
                if len(self._words) >= CACHED_WORDS:
                    self._words.pop(next(iter(self._words)))
                self._words[word] = found
        return found

    # what the index's own words offer: spelling, completion, suggestions

    def _read_vocabulary(self, con: sqlite3.Connection) -> None:
        self._indexed: dict[str, int] = dict(con.execute("SELECT term, doc FROM vocabulary"))
        df: Counter[str] = Counter()
        for term, count in self._indexed.items():
            if term[0] != "k":
                df[term[1:]] += count
        self.df = df
        self.spellings = Counter({w: c for w, c in df.items() if c >= self._often and len(w) > 3})
        aliases = [name for f in self.st.facets for name in f.aliases]
        for w in (w for name in aliases for w in name.split() if len(w) > 3):
            self.spellings[w] += 5
        phrases = (*self.st.words.groups, *self.st.words.meanings)
        for w in (w for phrase in phrases for w in phrase if len(w) > 3):
            self.spellings[w] += 1
        self._by_letter: dict[str, list[str]] = {}
        for w in self.spellings:
            self._by_letter.setdefault(w[0], []).append(w)
        self._sorted = sorted(df)
        first = {name.split(" ", 1)[0] for name in aliases}
        keys = (self.st.words.tokens(name) for name in self.spread_names)
        self._alias_names = " | ".join(f" {' '.join(k)} " for k in keys if not first.isdisjoint(k))
        self._read_suggestions(con)

    @property
    def _often(self) -> int:
        return 3 if self.n > 5000 else 1

    def _read_suggestions(self, con: sqlite3.Connection) -> None:
        st = self.st
        live = Counter(map(self.spread.__getitem__, self.positions(self.live)))
        titles = con.execute(
            "SELECT title, count(*) FROM docs WHERE active GROUP BY title_key HAVING count(*) >= ?",
            (self._often,),
        )
        tags = con.execute("SELECT key, name FROM tags")
        named = [f for f in st.facets if f.aliases]
        self._suggested: list[tuple[str, str, int]] = [
            *(("title", title, count) for title, count in titles),
            *((st.spread, self.spread_names[c], count) for c, count in live.items()),
            *((st.tags, s, c) for k, s in tags if (c := self._indexed.get("k" + k, 0))),
            *(
                (f.column, value, count)
                for f in named
                for value, found in self.facets[f.column].items()
                if (count := (found & self.live).bit_count())
            ),
        ]
        starts = [
            (" ".join(words[at:]), at, i)
            for i, (_, text, _) in enumerate(self._suggested)
            for words in [st.words.tokens(text)]
            for at in range(min(len(words), 4))
        ]
        # An alias leads to the value it stands for, whose own name may begin otherwise.
        for f in named:
            listed = {text: i for i, (kind, text, _) in enumerate(self._suggested)
                      if kind == f.column}  # fmt: skip
            starts += [(name, 0, listed[v]) for name, v in f.aliases.items() if v in listed]
        self._starts = sorted(starts)

    def suggest(self, q: str, most: int = 8) -> list[dict[str, str]]:
        key = " ".join(self.st.words.tokens(q))
        if not key:
            return []
        low = bisect_left(self._starts, (key,))
        high = bisect_left(self._starts, (key + "\U0010ffff",))
        best: dict[int, tuple[bool, int]] = {}
        for _, at, i in self._starts[low:high]:
            best[i] = max(best.get(i, (False, 0)), (at == 0, self._suggested[i][2]))
        out: list[dict[str, str]] = []
        kinds: Counter[str] = Counter()
        seen: set[str] = set()
        for i in nlargest(most * 6, best, key=lambda i: (*best[i], -i)):
            kind, text, _ = self._suggested[i]
            if text.casefold() in seen or kinds[kind] >= most // 2 + 1:
                continue
            seen.add(text.casefold())
            kinds[kind] += 1
            out.append({"kind": kind, "text": text})
        return out[:most]

    def completions(self, start: str, most: int = 6) -> list[str]:
        """The commonest words that begin like this, for a word still being typed."""
        low = bisect_left(self._sorted, start)
        high = bisect_left(self._sorted, start + "\U0010ffff")
        return nlargest(most, self._sorted[low:high], key=self.df.__getitem__)

    def is_known(self, word: str) -> bool:
        return (
            word in self.st.words.stop
            or word in self.spellings
            or word in self.df
            or word.removesuffix("s") in self.df
            or word + "s" in self.df
        )

    def spell(self, word: str) -> str:
        """The likeliest word meant by one the index hardly knows, or the word itself."""
        found = self._spelled.get(word)
        if found is None:
            if len(self._spelled) > 5000:
                self._spelled.clear()
            found = self._spelled[word] = self._spell(word)
        return found

    def _spell(self, word: str) -> str:
        count = self.df.get(word, 0)
        if word in self.st.words.stop or word in self.st.words.special or count >= 5:
            return word
        near = [w for w in one_edit(word) if w in self.spellings and w != word]
        if self.is_known(word):  # rare but real, unless a very common word is one slip away
            best = max(near, key=self.spellings.__getitem__, default=word)
            rare = len(word) > 5 and self.spellings[best] >= 100 * (count + 1)
            return best if rare and best.removesuffix("s") != word.removesuffix("s") else word
        if not near and len(word) > 6:
            letters = set(word)
            near = [
                w
                for w in self._by_letter.get(word[0], ())
                if abs(len(w) - len(word)) <= 2
                and len(letters ^ set(w)) <= 4
                and distance(word, w) <= 2
            ]
        return max(near, key=lambda w: (self.spellings[w], w), default=word)

    def in_a_name(self, words: Sequence[str], i: int, size: int) -> bool:
        """Whether the alias at `words[i]` is part of a `spread` value's name, as a city is in
        "Bank of Baroda"."""
        spans = (words[max(0, i - 1) : i + size], words[i : i + size + 1])
        return any(len(s) > size and f" {' '.join(s)} " in self._alias_names for s in spans)


def _folded(values: dict[Any, int]) -> dict[str, int]:
    out: dict[str, int] = {}
    for value, found in values.items():
        name = str(value).casefold()
        out[name] = out.get(name, 0) | found
    return out


@dataclass(frozen=True)
class View:
    """The index during one request, for an app's own filters and lookups."""

    index: Snapshot
    con: sqlite3.Connection
    now: datetime

    def docs(self, sql: str, *args: object) -> int:
        """The set of the docs that a statement on the file gives as `d`."""
        return self.index.docs(self.con, sql, *args)

    def tagged(self, tag: str) -> int:
        """The docs with a tag, or with it as a word of one."""
        key = self.index.st.words.key(tag)
        return self.index.cached(
            "tag", key, lambda: self.index.match(self.con, "k" + key, "s" + key)
        )


class LocalIndex:
    """The index as a server reads it. Safe to use from many threads, also during `refresh`.

    `path` names it: the files are beside it, named after it.
    """

    def __init__(self, path: Path, st: LocalType, clock: Clock) -> None:
        self.path = path
        self.st = st
        self._clock = clock
        self._lock = threading.Lock()
        self._snapshot: Snapshot | None = None

    def refresh(self) -> bool:
        """Load the newest version, if there is one. Searches go on with the last one meanwhile."""
        file = current_file(self.path)
        if file is None:
            return False
        old = self._snapshot
        pool = old.pool if old and old.pool.file == file else _Pool(file)
        con = pool.take()
        try:
            con.execute("BEGIN")
            generation = int(read_meta(con).get("generation", 0))
            if old and old.pool is pool and old.generation == generation:
                return False
            new = Snapshot(self.st, con, pool, generation, old.searched() if old else ())
        except BaseException:
            if not old or old.pool is not pool:
                pool.close()  # Windows can't delete a damaged file that is open
            raise
        finally:
            if con.in_transaction:
                con.execute("ROLLBACK")
            pool.give(con)
        with self._lock:
            self._snapshot = new
            if old and old.pool is not pool:
                old.pool.close()
        return True

    @contextmanager
    def use(self) -> Iterator[View]:
        with self._lock:
            snapshot = self._snapshot
            if snapshot is None:
                raise ServiceUnavailable("the search index is being built; try again in a minute")
            con = snapshot.pool.take()
        try:
            yield View(snapshot, con, self._clock.now())
        finally:
            with self._lock:
                snapshot.pool.give(con)

    @property
    def version(self) -> str:
        """Another one whenever a search may answer differently."""
        s = self._snapshot
        return f"{s.pool.file.stem}-{s.generation}" if s else "none"

    def close(self) -> None:
        with self._lock:
            if self._snapshot:
                self._snapshot.pool.close()
            self._snapshot = None


def read_meta(con: sqlite3.Connection) -> dict[str, str]:
    """What the file says of itself; `synced_at` is how far it has come."""
    return dict(con.execute("SELECT key, value FROM meta"))


# --- what a query means ---------------------------------------------------------------------------


@dataclass
class _Meaning:
    concepts: list[tuple[Phrase, ...]] = field(default_factory=list)  # any of; all of
    filters: dict[str, Any] = field(default_factory=dict)
    corrected: str | None = None
    key: str = ""  # the words searched for, as in `LocalType.title_key`


def _understand(q: str, index: Snapshot) -> _Meaning:
    vocabulary = index.st.words
    out = _Meaning()
    text = fold(" ".join(q.split()))
    for pattern, name in vocabulary.numbers:

        def take(m: re.Match[str], name: str = name) -> str:
            out.filters[name] = int(m[1])
            return " "

        text = pattern.sub(take, text)
    typing = q[-1:].isalnum()

    def spell(m: re.Match[str]) -> str:
        word = m[0]
        if typing and m.end() == len(text) and index.completions(word, 1):
            return word
        return index.spell(word)

    fixed = re.sub(r"[^\W\d_]{4,}", spell, text)
    if fixed != text:
        out.corrected = " ".join(fixed.split())
    words = _take_filters(vocabulary.tokens(fixed), index, out)
    kept = [w for w in words if w not in vocabulary.stop]
    out.key = " ".join(kept)
    i = 0
    while i < len(kept) and len(out.concepts) < MAX_CONCEPTS:
        for size in range(min(vocabulary.longest, len(kept) - i), 0, -1):
            if group := vocabulary.groups.get(tuple(kept[i : i + size])):
                break
        else:
            size = 1
            last = typing and i == len(kept) - 1
            group = _spelled(kept[i], index, last)
        if group not in out.concepts:
            out.concepts.append(group)
        i += size
    return out


def _spelled(word: str, index: Snapshot, last: bool) -> tuple[Phrase, ...]:
    """A word, its singular or plural, and for the last one what it may be the start of."""
    forms = [word]
    if len(word) > 3:
        forms += [w for w in (word + "s", word.removesuffix("s")) if w in index.df]
    if last and len(word) > 1:
        ends = index.completions(word)
        # "java" is a word of its own, not the start of "javascript"; "engin" is not
        if ends and index.df[ends[0]] >= 20 * index.df.get(word, 0):
            forms += ends
    return tuple((w,) for w in dict.fromkeys(forms))


def _take_filters(words: list[str], index: Snapshot, out: _Meaning) -> list[str]:
    """Move the words that name a facet's value or set a filter from the text to the filters."""
    kept: list[str] = []
    i = 0
    while i < len(words):
        size = 0
        for size in (3, 2, 1):
            span = tuple(words[i : i + size])
            if len(span) < size:
                continue
            after = words[i + size] if i + size < len(words) else ""
            if meant := _meant(span, after, index) or _alias(words, i, size, index):
                name, value = meant
                if isinstance(value, list):
                    value = [*out.filters.get(name, ()), *value]
                out.filters[name] = value
                break
        else:
            kept.append(words[i])
        i += size
    return kept


def _meant(span: Phrase, after: str, index: Snapshot) -> tuple[str, Any] | None:
    vocabulary = index.st.words
    meant = vocabulary.meanings.get(span)
    if meant is None or after in vocabulary.unless.get(span[0], ()):
        return None
    name, value = meant
    return name, [value] if name in index.st.lists else value


def _alias(words: list[str], i: int, size: int, index: Snapshot) -> tuple[str, Any] | None:
    phrase = " ".join(words[i : i + size])
    for f in index.st.facets:
        if (value := f.aliases.get(phrase)) and not index.in_a_name(words, i, size):
            return f.column, list(f.wide.get(phrase, (value,)))
    return None


# --- search ---------------------------------------------------------------------------------------


def search(
    index: LocalIndex,
    query: str,
    filters: Mapping[str, Any],
    *,
    sort: str = "relevance",
    limit: int,
    offset: int = 0,
) -> LocalPage:
    """The results for a query and parsed filters; an empty query lists the newest first.

    Records no longer listed are left out unless `include_inactive`. `sort` is "relevance",
    "newest" or one of `LocalType.sorts`.
    """
    if len(query) > MAX_QUERY_CHARS:
        raise ValidationFailed(f"a search is at most {MAX_QUERY_CHARS} characters")
    if sort not in ("relevance", "newest", *index.st.sorts):
        raise ValidationFailed("no such sort")
    if limit < 0 or offset < 0:
        raise ValidationFailed("'limit' and 'offset' must not be negative")
    started = time.perf_counter()
    with index.use() as view:
        page = _search(view, query, filters, sort, limit, offset)
    page.took_ms = round((time.perf_counter() - started) * 1000, 2)
    return page


class _Layer(NamedTuple):
    """Docs whose text matches, under some filters."""

    text: int
    filters: dict[str, int]

    def found(self, without: str | None = None) -> int:
        found = self.text
        for name, allowed in self.filters.items():
            if name != without:
                found &= allowed
        return found


def _search(
    view: View, query: str, filters: Mapping[str, Any], sort: str, limit: int, offset: int
) -> LocalPage:
    s, con = view.index, view.con
    meaning = _understand(query, s)
    asked = allowed(view, filters)
    meant = allowed(view, {k: v for k, v in meaning.filters.items() if k not in asked})
    concepts = [_concept(s, con, alts) for alts in meaning.concepts]
    if s.live != s.full and not filters.get(_LIVE):
        # From the words too, or what is no longer listed would say how rare they are.
        asked[_LIVE] = s.live
        concepts = [Word(*(found & s.live for found in c)) for c in concepts]
    concepts = [c for c in concepts if c.any]
    if meaning.concepts and not concepts:
        layers = [_Layer(0, asked)]
    else:
        layers = _layers(s, concepts, asked, meant)
    whole = layers[0].found()
    found = whole
    for layer in layers[1:]:
        found |= layer.found()
    if sort == "newest":
        order: Iterable[int] = _in_turn(s, [whole, found])
    elif sort in s.st.sorts:
        ranked = s.highest(s.st.sorts[sort])
        flags = format(found, f"0{s.n}b") if s.n else ""
        order = chain((i for i in ranked if flags[i] == "1"), s.positions(found & ~s.bits(ranked)))
    else:
        spread = s.st.spread not in asked
        order = _by_relevance(view, meaning, concepts, layers, whole, spread)
    shown = list(islice(order, offset, offset + limit))
    return LocalPage(
        items=cards(con, [s.ids[i] for i in shown]),
        total=found.bit_count(),
        limit=limit,
        offset=offset,
        took_ms=0.0,
        corrected=meaning.corrected,
        facets=None if offset else _facets(s, layers),
    )


def allowed(view: View, filters: Mapping[str, Any]) -> dict[str, int]:
    """The set that each of some parsed filters allows; one that limits nothing is left out."""
    out: dict[str, int] = {}
    for f in view.index.st.filters.filters:
        if f.name in filters and f.local is not None:
            found = f.local(filters[f.name], view)
            if found is not None:
                out[f.name] = found
    return out


def _in_turn(s: Snapshot, tiers: Iterable[int], seen: int = 0) -> Iterator[int]:
    """Each tier newest first, without what came before."""
    for tier in tiers:
        yield from s.positions(tier & ~seen)
        seen |= tier


def _any_of(sets: Iterable[int]) -> int:
    found = 0
    for one in sets:
        found |= one
    return found


def _all_of(s: Snapshot, sets: Iterable[int]) -> int:
    found = s.full
    for one in sets:
        found &= one
    return found


def _concept(s: Snapshot, con: sqlite3.Connection, alts: tuple[Phrase, ...]) -> Word:
    found = [[s.word(con, w) for w in words] for words in alts]
    return Word(*(_any_of(_all_of(s, (w[f] for w in words)) for words in found) for f in range(4)))


def _layers(
    s: Snapshot, concepts: list[Word], asked: dict[str, int], meant: dict[str, int]
) -> list[_Layer]:
    """Every word first; with too few hits also fewer words, then any value of the facets that the
    query named. The other filters read from it are dropped only when nothing at all fits them."""
    every = _all_of(s, (c.any for c in concepts))
    strict = {**asked, **meant}
    named = {f.column for f in s.st.facets if f.aliases}
    stages = [strict]
    if concepts and meant:  # with no words, the filters are all there is to go by
        stages.append({k: v for k, v in strict.items() if k not in named or k in asked})
        stages.append(asked)
    layers: list[_Layer] = []
    found = 0
    for stage, filters in enumerate(stages):
        if stage == 2 and found:
            break
        for text in _fewer_words(s, concepts, every):
            layer = _Layer(text, filters)
            hits = layer.found()
            if not layers or hits & ~found:
                layers.append(layer)
                found |= hits
            if found.bit_count() >= ENOUGH:
                return layers
    return layers


def _fewer_words(s: Snapshot, concepts: list[Word], every: int) -> Iterator[int]:
    yield every
    common = sorted(range(len(concepts)), key=lambda i: -concepts[i].any.bit_count())
    for dropped in range(1, len(concepts)):
        for left_out in combinations(common, dropped):
            kept = [c for i, c in enumerate(concepts) if i not in left_out]
            yield _all_of(s, (c.strong for c in kept))


def _by_relevance(
    view: View,
    meaning: _Meaning,
    concepts: list[Word],
    layers: list[_Layer],
    whole: int,
    spread: bool,
) -> Iterable[int]:
    s = view.index
    tiers = [layer.found() for layer in layers]
    if concepts:
        same = view.docs("SELECT id AS d FROM docs WHERE title_key = ?", meaning.key)
        in_title = _all_of(s, (c.title for c in concepts))
        strong = _all_of(s, (c.strong for c in concepts))
        tiers = [whole & same, whole & in_title, whole & strong, *tiers]
    window = _candidates(s, tiers)
    now = view.now.timestamp()
    ranked = _rank(s, window, concepts, meaning.key, whole, now, spread=spread)

    def rest() -> Iterator[int]:
        yield from _in_turn(s, tiers, seen=s.bits(ranked))

    return chain(ranked, rest())


def _candidates(s: Snapshot, tiers: list[int]) -> list[int]:
    """The docs worth scoring, no more than a few of any one `spread` value."""
    out: list[int] = []
    per: Counter[int] = Counter()
    for i in islice(_in_turn(s, tiers), WINDOW * 10):
        value = s.spread[i]
        per[value] += 1
        if per[value] <= WINDOW_PER_VALUE:
            out.append(i)
            if len(out) == WINDOW:
                break
    return out


def _rank(
    s: Snapshot,
    window: list[int],
    concepts: list[Word],
    key: str,
    whole: int,
    now: float,
    *,
    spread: bool,
) -> list[int]:
    size = s.n // 8 + 1
    listed = s.live.bit_count()
    idf = [math.log(1 + listed / (c.any.bit_count() + 0.5)) for c in concepts]
    fields = [
        [(found.to_bytes(size, "little"), w * f) for found, f in zip(c, FIELD_WEIGHTS, strict=True)]
        for c, w in zip(concepts, idf, strict=True)
    ]
    total = sum(idf) or 1.0
    every = whole.to_bytes(size, "little")
    phrase = f" {key} "
    scored: list[tuple[int, float, int]] = []
    for p in window:
        bit = s.n - 1 - p
        byte, mask = bit >> 3, 1 << (bit & 7)
        score = 1.0
        if concepts:
            text = 0.0
            for levels in fields:
                for flags, weight in levels:
                    if flags[byte] & mask:
                        text += weight
                        break
            title = s.titles[p]
            score = text / total / (0.8 + 0.05 * (title.count(" ") + 1))
            if title == key:
                score *= EXACT_TITLE
            elif phrase in f" {title} ":
                score *= PHRASE
        age = max(0.0, now - s.stamps[p]) / 86400
        score *= (OLDEST + (1 - OLDEST) * math.exp(-age / FADE_DAYS)) * s.boosts[p]
        scored.append((1 if every[byte] & mask else 0, score, p))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    if spread:
        per: Counter[int] = Counter()
        for at, (full, score, p) in enumerate(scored):
            value = s.spread[p]
            scored[at] = (full, score * max(REPEAT_FLOOR, 1 - REPEAT * per[value]), p)
            per[value] += 1
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return [p for _, _, p in scored]


def _facets(s: Snapshot, layers: list[_Layer]) -> dict[str, list[tuple[str, int]]]:
    """How many of the docs found have each value, as if the facet's own filter were not set."""
    out: dict[str, list[tuple[str, int]]] = {}
    everything = _any_of(layer.found() for layer in layers)

    def base(name: str) -> int:
        if any(name in layer.filters for layer in layers):
            return _any_of(layer.found(without=name) for layer in layers)
        return everything

    for name, values in s.facets.items():
        out[name], _ = _largest(base(name), values)
    found = base(s.st.spread)
    count = found.bit_count()
    # Going through the docs is faster than through the values, unless there are many docs.
    top, least = _largest(found, s.big) if count > BROAD else ([], -1)
    if least < s.next_size:  # a smaller value may belong there: count them all
        if count < BROAD // 4:
            spread: Iterable[int] = map(s.spread.__getitem__, s.positions(found))
        else:
            flags = format(found, f"0{s.n}b").encode().translate(_FLAGS)
            spread = compress(s.spread, flags)
        best = sorted((-c, s.spread_names[i]) for i, c in Counter(spread).items())
        top = [(name, -count) for count, name in best[:FACET_SIZE]]
    out[s.st.spread] = top
    return out


def _largest(found: int, values: dict[str, int]) -> tuple[list[tuple[str, int]], int]:
    """The values most of the docs have, and the count another would have to beat. `values` has the
    largest first, so counting stops where no other can get in."""
    top: list[tuple[int, str]] = []
    for value, members in values.items():
        if len(top) == FACET_SIZE and members.bit_count() <= -top[-1][0]:
            break
        if count := (found & members).bit_count():
            top.append((-count, value))
            top.sort()
            del top[FACET_SIZE:]
    return [(v, -count) for count, v in top], -top[-1][0] if len(top) == FACET_SIZE else 0


_FLAGS = bytes.maketrans(b"01", b"\0\1")


def cards(con: sqlite3.Connection, docs: Sequence[int]) -> list[dict[str, Any]]:
    """The cards of docs by their numbers, in the same order."""
    marks = ",".join("?" * len(docs))
    sql = f"SELECT json_group_object(id, json(card)) FROM cards WHERE id IN ({marks})"
    found = json.loads(con.execute(sql, docs).fetchone()[0])
    return [found[key] for d in docs if (key := str(d)) in found]  # one may have gone since


# --- like one record, suggestions -----------------------------------------------------------------


def doc_of(view: View, record_id: str) -> int | None:
    """The number of the doc that a record is in. A doc is found by every record it stands for."""
    row = view.con.execute("SELECT doc FROM records WHERE id = ?", (record_id,)).fetchone()
    return row[0] if row else None


def similar(
    view: View,
    doc: int,
    *,
    closeness: Callable[[Mapping[str, Any], Mapping[str, Any]], float],
    most: int = 6,
) -> list[dict[str, Any]]:
    """The cards of docs with another `spread` value that share the title's words, one of each
    value: first those that share most of them, then the nearest. `closeness` adds up to about 1
    for how much the columns of two docs (`LocalType.columns`) agree."""
    s, con = view.index, view.con
    columns = s.st.columns
    marks = ", ".join(columns)
    row = con.execute(f"SELECT title_key, {marks} FROM docs WHERE id = ?", (doc,)).fetchone()
    if row is None:
        return []
    title_words, own = set(row[0].split()), dict(zip(columns, row[1:], strict=True))
    words = sorted((w for w in title_words if w not in s.st.words.stop), key=lambda w: (s.df[w], w))
    words = words[-3:]  # the rarest are product names and codes
    picked: dict[str, tuple[float, int]] = {}
    while words and len(picked) < most:
        rows = con.execute(
            f"SELECT id, title_key, {marks} FROM docs WHERE active AND id IN ("
            "SELECT rowid FROM words WHERE words MATCH ? ORDER BY rowid DESC LIMIT 60)",
            (" AND ".join(f'"t{w}"' for w in words),),
        )
        for other, title, *values in rows:
            facts = dict(zip(columns, values, strict=True))
            name = facts[s.st.spread]
            if name == own[s.st.spread] or other == doc:
                continue
            shared = len(set(title.split()) & title_words) / max(len(title.split()), 1)
            score = len(words) + shared + closeness(own, facts)
            if score > picked.get(name, (0.0, 0))[0]:
                picked[name] = (score, other)
        words = words[1:]
    return cards(con, [other for _, other in nlargest(most, picked.values())])


def suggest(index: LocalIndex, q: str) -> list[dict[str, str]]:
    """What a query that begins like this may become, as {"kind", "text"}: titles, `spread`
    values, tags and the values of facets with aliases."""
    with index.use() as view:
        found = view.index.suggest(q)
        if not found and (corrected := _understand(q + " ", view.index).corrected):
            found = view.index.suggest(corrected)
        return found
