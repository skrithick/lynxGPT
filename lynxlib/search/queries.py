"""Reading records: keyword and semantic search, one record, and the change feed."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import reduce
from typing import Any, Literal

from sqlalchemy import (
    ColumnElement,
    Float,
    Integer,
    Select,
    Table,
    Text,
    any_,
    bindparam,
    cast,
    exists,
    func,
    literal_column,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, TSQUERY, TSVECTOR

from lynxlib.core.errors import (
    LLM_UNAVAILABLE,
    ConfigError,
    LLMBudgetError,
    LLMCallError,
    LLMDisabledError,
    LynxError,
    ValidationFailed,
)
from lynxlib.db import Database
from lynxlib.documents.text import storable
from lynxlib.llm import LLMClient
from lynxlib.records.record import RecordType
from lynxlib.registry.models import Site
from lynxlib.retrieval.models import EMBED_DIM
from lynxlib.search.filters import FilterSet

Sort = Literal["relevance", "newest"]

MAX_QUERY_CHARS = 1000
_PLAIN_WORD = re.compile(r"[^\W_]+")
# Dashes that are punctuation: a run of them, or one with no word after it. Each "-" of a run
# would exclude what follows, and `websearch_to_tsquery` gives up on some thirty in a row. It
# skips these characters between them: white space, U+180E and the marks ! & ( ) < |.
_DASHES = re.compile(r"-(?:[\s\u180e!&()<|]*-)+|(?<!\w)-(?=\s|$)")
_EXCLUSION = re.compile(r"(?<!\w)-\S")
# PostgreSQL's english.stop: words that text search drops, so no synonym group may hold one.
STOP_WORDS = frozenset(
    """i me my myself we our ours ourselves you your yours yourself yourselves he him his himself
    she her hers herself it its itself they them their theirs themselves what which who whom this
    that these those am is are was were be been being have has had having do does did doing a an
    the and but if or because as until while of at by for with about against between into through
    during before after above below to from up down in out on off over under again further then
    once here there when where why how all any both each few more most other some such no nor not
    only own same so than too very s t can will just don should now""".split()  # noqa: SIM905
)
# Columns that are only for searching, never returned.
_VECTOR = "embedding"
# Names that results give their own meaning.
_RESERVED = frozenset(
    {"site", "total", "snippet", "distance", "changes"}
    | {"record_id", "kind", "diff", "reactivated", "created_at", "at"}
)
_ENGLISH: ColumnElement[Any] = literal_column("'english'::regconfig")
_SIMPLE: ColumnElement[Any] = literal_column("'simple'::regconfig")


class SemanticUnavailable(LynxError):
    code = "semantic_unavailable"
    http_status = 503


@dataclass(frozen=True)
class SearchType:
    """How one record type is searched. The columns are named as in its table.

    `summary` are the columns a search returns, beside `id`, `is_active` and the site's slug.
    `newest` are the columns that "newest" sorts by: the first that is not empty. `title` is
    matched loosely word by word and ranked first; `fuzzy` names further text columns matched
    loosely as a whole. `vector` is the `tsvector` column that keyword search reads. `body` is the
    column that snippets are cut from.

    `detail` are further columns shown to a model that asks for one record.

    `synonyms` are groups of plain words that a search treats as one. None may be a word that
    English text search drops, such as "the" (see `STOP_WORDS`).
    """

    kind: RecordType
    filters: FilterSet
    summary: tuple[str, ...]
    newest: tuple[str, ...]
    title: str
    vector: str
    fuzzy: tuple[str, ...]
    synonyms: tuple[tuple[str, ...], ...] = ()
    body: str | None = None
    detail: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        table = self.table
        body = () if self.body is None else (self.body,)
        for name, columns in (
            ("summary", self.summary),
            ("newest", self.newest),
            ("title", (self.title,)),
            ("vector", (self.vector,)),
            ("fuzzy", self.fuzzy),
            ("body", body),
            ("detail", self.detail),
        ):
            if unknown := [c for c in columns if c not in table.c]:
                raise ValueError(f"{name}: {table.name} has no column {', '.join(unknown)}")
        if not self.newest:
            raise ValueError("newest: name a column to sort by")
        if not isinstance(table.c[self.vector].type, TSVECTOR):
            raise ValueError(f"vector: {self.vector} is not a tsvector column")
        for name, columns in (("summary", (self.title, *self.summary)), ("detail", self.detail)):
            if bad := sorted(set(columns) & {_VECTOR, self.vector, *_RESERVED}):
                raise ValueError(f"{name}: cannot return {', '.join(bad)}")
        if taken := [c for c in ("site", "changes") if c in table.c]:
            raise ValueError(f"{table.name} has a column named {', '.join(taken)}")
        words = [w.casefold() for group in self.synonyms for w in group]
        if any(len(group) < 2 for group in self.synonyms):
            raise ValueError("synonyms: a group has two words or more")
        if bad := [w for w in words if not _PLAIN_WORD.fullmatch(w)]:
            raise ValueError(f"synonyms: not plain words: {bad}")
        if dropped := [w for w in words if w in STOP_WORDS]:
            raise ValueError(f"synonyms: words that text search drops: {', '.join(dropped)}")
        if len(words) != len(set(words)):
            raise ValueError("synonyms: a word is in two groups, or twice in one")

    @property
    def table(self) -> Table:
        return self.kind.table


@dataclass(slots=True)
class SearchPage:
    items: list[dict[str, Any]]
    total: int


# --- arguments ------------------------------------------------------------------------------------


def _check_text(name: str, value: str) -> str:
    if storable(value) != value:
        raise ValidationFailed(f"'{name}' holds a null character or a broken character")
    return value


def _check_count(name: str, value: int) -> None:
    if not 0 <= value < 2**31:
        raise ValidationFailed(f"'{name}' is out of range")


def _check_query(query: str) -> str:
    if len(query) > MAX_QUERY_CHARS:
        raise ValidationFailed(f"a search is at most {MAX_QUERY_CHARS} characters")
    return _check_text("query", query).strip()


# --- what the searches share ----------------------------------------------------------------------


def _summary(st: SearchType) -> list[Any]:
    names = dict.fromkeys(("id", st.title, *st.summary, "is_active"))
    return [st.table.c[n] for n in names]


def _extra(st: SearchType, snippet_chars: int) -> list[Any]:
    if not snippet_chars or st.body is None:
        return []
    return [func.left(func.coalesce(st.table.c[st.body], ""), snippet_chars).label("snippet")]


def _select(
    st: SearchType,
    filters: Mapping[str, Any],
    exclude_ids: Sequence[str],
    *columns: Any,
) -> Select[Any]:
    table = st.table
    statement: Select[Any] = (
        select(*_summary(st), Site.slug.label("site"), *columns)
        .select_from(table)
        .join(Site, Site.id == table.c.site_id)
        .where(*st.filters.where(filters, st.kind.model))
    )
    # One array parameter, however many ids there are; what cannot be stored cannot be a row.
    if left_out := [i for i in exclude_ids if storable(i) == i]:
        ids = bindparam("left_out", left_out, type_=ARRAY(Text))
        statement = statement.where(~(table.c.id == any_(ids)))
    return statement


def _rows(result: Any) -> list[dict[str, Any]]:
    return [dict(row._mapping) for row in result]


# --- keyword search -------------------------------------------------------------------------------


def _one_word_each(st: SearchType, query: str) -> str:
    """The query with every word of a synonym group written as the group's first."""
    for group in st.synonyms:
        words = "|".join(map(re.escape, group))
        query = re.sub(rf"\b(?:{words})\b", group[0], query, flags=re.IGNORECASE)
    return query


def _either(a: ColumnElement[Any], b: ColumnElement[Any]) -> ColumnElement[Any]:
    return a.op("||", return_type=TSQUERY)(b)


def _words(st: SearchType, config: ColumnElement[Any], query: str) -> ColumnElement[Any]:
    """The parsed search, in which the first word of a synonym group means any of them.

    `ts_rewrite` works on the parsed query, so no text of the search or of a group can break it.
    """
    parsed: ColumnElement[Any] = func.websearch_to_tsquery(config, query, type_=TSQUERY)
    for group in st.synonyms:
        each: list[ColumnElement[Any]] = [
            func.plainto_tsquery(config, word, type_=TSQUERY) for word in group
        ]
        any_of = reduce(_either, each)
        parsed = func.ts_rewrite(parsed, each[0], any_of, type_=TSQUERY)
    return parsed


def _page(rows: list[dict[str, Any]]) -> SearchPage:
    total = int(rows[0]["total"]) if rows else 0
    for row in rows:
        del row["total"]
    return SearchPage(rows, total)


async def keyword_search(
    db: Database,
    st: SearchType,
    query: str,
    filters: Mapping[str, Any],
    *,
    sort: Sort = "relevance",
    limit: int,
    offset: int = 0,
    exclude_ids: Sequence[str] = (),
    snippet_chars: int = 0,
) -> SearchPage:
    """Full-text and trigram search; an empty query lists the newest records.

    Needs the `pg_trgm` extension. When no record has all the words of a phrase, those with any
    of them are found instead. A search that excludes a word ("-word") gets neither that nor the
    loose matching, which would bring the word back. `total` counts every match, but is 0 on a
    page past the last.
    """
    q = _one_word_each(st, _DASHES.sub(" ", _check_query(query)).strip())
    excluding = _EXCLUSION.search(q) is not None
    for name, value in (("limit", limit), ("offset", offset), ("snippet_chars", snippet_chars)):
        _check_count(name, value)
    table = st.table
    title, vector = table.c[st.title], table.c[st.vector]
    newest = func.coalesce(*(table.c[n] for n in st.newest)).desc()
    total = func.count().over().label("total")
    base = _select(st, filters, exclude_ids, total, *_extra(st, snippet_chars))

    def matching(words: ColumnElement[Any]) -> Select[Any]:
        full_text = vector.bool_op("@@")(words)
        if excluding:
            return base.where(full_text)
        loose = [table.c[n].bool_op("%")(q) for n in st.fuzzy]
        return base.where(or_(full_text, title.bool_op("%>")(q), *loose))

    async def run(statement: Select[Any], score: ColumnElement[Any] | None = None) -> SearchPage:
        order = [newest, table.c.id]
        if score is not None and sort == "relevance":
            order.insert(0, score.desc())
        async with db.read() as s:
            rows = _rows(await s.execute(statement.order_by(*order).limit(limit).offset(offset)))
        return _page(rows)

    if not q:
        return await run(base)
    every_word = _words(st, _ENGLISH, q)
    shown = func.coalesce(title, "")
    close_title = func.word_similarity(q, shown, type_=Float)
    # English stemming also turns "international" into "intern", so exact title words rank first.
    exact = func.to_tsvector(_SIMPLE, shown).bool_op("@@")(_words(st, _SIMPLE, q))
    score = (
        func.ts_rank_cd(vector, every_word, type_=Float)
        + close_title
        + cast(exact, Integer)
        + func.similarity(shown, q, type_=Float)
    )
    page = await run(matching(every_word), score)
    if page.items or excluding or " " not in q:
        return page
    if offset:  # past the last page of what has every word, or nothing has
        async with db.read() as s:
            if await s.scalar(select(matching(every_word).exists())):
                return page
    # A natural phrase rarely has every word in one record, so accept any of them. Nearly every
    # record then matches somewhere in its text, so rank on the title alone.
    any_word = cast(func.replace(cast(every_word, Text), " & ", " | "), TSQUERY)
    in_title = func.to_tsvector(_ENGLISH, shown)
    return await run(
        matching(any_word), func.ts_rank_cd(in_title, any_word, type_=Float) + close_title
    )


# --- semantic search ------------------------------------------------------------------------------


async def semantic_search(
    db: Database,
    llm: LLMClient,
    st: SearchType,
    query: str,
    filters: Mapping[str, Any],
    *,
    limit: int,
    exclude_ids: Sequence[str] = (),
    snippet_chars: int = 0,
) -> SearchPage:
    """The records nearest in meaning, of those embedded with the current model.

    Exact ordering whenever filters narrow. `total` is the number returned.
    """
    q = _check_query(query)
    _check_count("limit", limit)
    _check_count("snippet_chars", snippet_chars)
    table = st.table
    try:
        [vector] = await llm.embed([q or table.name], task="query")
    except (LLMDisabledError, LLMBudgetError, LLMCallError) as exc:
        why = LLM_UNAVAILABLE if isinstance(exc, LLMCallError) else exc.message
        raise SemanticUnavailable(f"semantic search is unavailable: {why}") from exc
    if len(vector) != EMBED_DIM:
        raise ConfigError(
            f"the embedding model returned {len(vector)} numbers but the table holds "
            f"{EMBED_DIM}; set LLM_EMBED_DIM={EMBED_DIM}"
        )
    distance = table.c.embedding.cosine_distance(vector).label("distance")
    comparable = (table.c.embedding.is_not(None), table.c.embedded_with == llm.embed_id)
    statement = _select(st, filters, exclude_ids, distance, *_extra(st, snippet_chars))
    statement = statement.where(*comparable)
    if st.filters.is_narrowed(filters):
        found = statement.cte("found").prefix_with("MATERIALIZED")
        statement = select(found).order_by(found.c.distance, found.c.id).limit(limit)
    else:
        statement = statement.order_by(distance, table.c.id).limit(limit)
    # A write session, never committed: ending it rolls back, which undoes the setting below.
    async with db.session() as s:
        # The index filters only after picking its nearest rows; without this, rows of another
        # model or inactive ones could use up every pick and leave few results or none.
        await s.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        rows = _rows(await s.execute(statement))
        if not rows and not await s.scalar(select(exists().where(*comparable, table.c.is_active))):
            raise SemanticUnavailable("no record has an embedding yet")
    for row in rows:
        del row["distance"]
    return SearchPage(rows, len(rows))


# --- one record and the change feed ---------------------------------------------------------------


def _trim(value: Any, length: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= length else value[:length] + "…"
    if isinstance(value, list):
        return [_trim(x, length) for x in value]
    if isinstance(value, dict):
        return {k: _trim(x, length) for k, x in value.items()}
    return value


async def get_record(
    db: Database,
    st: SearchType,
    record_id: str,
    *,
    changes_limit: int = 20,
    text_max: int | None = None,
) -> dict[str, Any] | None:
    """The whole record but its vectors, with its latest changes, newest first.

    `text_max` cuts the values in the changes. None if there is no such record.
    """
    _check_count("changes_limit", changes_limit)
    if storable(record_id) != record_id:
        return None
    table = st.table
    log = st.kind.change_model
    columns = [c for c in table.c if c.name not in (_VECTOR, st.vector)]
    recent = (
        select(log.id, log.kind, log.reactivated, log.diff, log.created_at)
        .where(log.record_id == record_id)
        .order_by(log.created_at.desc(), log.id.desc())
        .limit(changes_limit)
        .subquery()
    )
    # One round trip: the changes ride along as a JSON array, in the subquery's order.
    as_json = (
        select(func.coalesce(func.json_agg(func.row_to_json(recent.table_valued())), text("'[]'")))
        .select_from(recent)
        .scalar_subquery()
    )
    statement = (
        select(*columns, Site.slug.label("site"), as_json.label("changes"))
        .select_from(table)
        .join(Site, Site.id == table.c.site_id)
        .where(table.c.id == record_id)
    )
    async with db.read() as s:
        row = (await s.execute(statement)).first()
    if row is None:
        return None
    record = dict(row._mapping)
    for change in record["changes"]:
        change["created_at"] = datetime.fromisoformat(change["created_at"])
        if text_max:
            change["diff"] = _trim(change["diff"], text_max)
    return record


async def recent_changes(
    db: Database,
    st: SearchType,
    *,
    kind: str | None = None,
    site: str | None = None,
    since: datetime | None = None,
    limit: int,
    text_max: int | None = None,
) -> list[dict[str, Any]]:
    """The change log, newest first, each entry with its record's `summary` as it is now.

    `id` is the entry's own, `record_id` the record's. `site` is a slug.
    """
    _check_count("limit", limit)
    table = st.table
    log = st.kind.change_model
    record = [table.c[n] for n in dict.fromkeys((st.title, *st.summary)) if n != "id"]
    statement = (
        select(
            log.id,
            log.record_id,
            log.kind,
            log.reactivated,
            log.diff,
            log.created_at,
            *record,
            Site.slug.label("site"),
        )
        .select_from(log)
        .join(table, table.c.id == log.record_id)
        .join(Site, Site.id == log.site_id)
        .order_by(log.created_at.desc(), log.id.desc())
        .limit(limit)
    )
    if kind:
        statement = statement.where(log.kind == _check_text("kind", kind))
    if site:
        statement = statement.where(Site.slug == _check_text("site", site))
    if since:
        statement = statement.where(log.created_at >= since)
    async with db.read() as s:
        rows = _rows(await s.execute(statement))
    if text_max:
        for row in rows:
            row["diff"] = _trim(row["diff"], text_max)
    return rows
