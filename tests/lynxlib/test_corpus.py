"""The vector store. Embeddings come from `FakeLLM`; rows are inserted directly where a test needs
exact vectors."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import AsyncIterator
from datetime import date
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from conftest import has_row_level_security, schema_differences
from lynxlib.core.errors import ConfigError, LLMQuotaError, UsageError
from lynxlib.db import Database, DbSettings, migrate
from lynxlib.deps import Settings
from lynxlib.llm import LLMSettings
from lynxlib.llm.fake import FakeLLM, hashed_embedding
from lynxlib.retrieval import (
    EMBED_DIM,
    Chunk,
    Corpus,
    CorpusVersion,
    RetrievalSettings,
    Source,
)


class AppBase(DeclarativeBase):
    """An app's own tables, kept out of the library's metadata."""


class Article(AppBase):
    __tablename__ = "test_article"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]
    url: Mapped[str]
    published: Mapped[date | None]


class Page(AppBase):
    __tablename__ = "test_page"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str | None]
    url: Mapped[str]


ARTICLES = Source(Article.id, Article.title, Article.url)
PAGES = Source(Page.id, Page.title, Page.url)
OTHER_MODEL = "other/1024"


@pytest.fixture
async def app_tables(db: Database) -> None:
    async with db.session() as s, s.begin():
        await (await s.connection()).run_sync(AppBase.metadata.create_all)


def make_llm(**over: Any) -> FakeLLM:
    return FakeLLM(settings=LLMSettings(_env_file=None, **over))


def make(db: Database, llm: FakeLLM | None = None, **sources: Source) -> Corpus:
    return Corpus(
        db,
        llm or make_llm(),
        name="docs",
        sources=sources or {"articles": ARTICLES, "pages": PAGES},
        settings=RetrievalSettings(_env_file=None),
    )


async def add(db: Database, *rows: object) -> None:
    async with db.session() as s, s.begin():
        s.add_all(rows)


def article(item_id: int, title: str = "T", published: date | None = None) -> Article:
    return Article(id=item_id, title=title, url=f"https://x/a/{item_id}", published=published)


def row(
    item_id: int,
    content: str,
    *,
    source: str = "articles",
    index: int = 0,
    model: str | None = "voyage-4-large/1024",
    vector: list[float] | None = None,
) -> Chunk:
    return Chunk(
        source=source,
        item_id=item_id,
        chunk_index=index,
        content=content,
        headings="",
        embedding=vector or hashed_embedding(content, EMBED_DIM),
        embedded_with=model,
    )


async def store(corpus: Corpus, db: Database, source: str, item_id: int, md: str) -> None:
    chunks = await corpus.embed("T", md, reuse=(source, item_id))
    async with db.session() as s, s.begin():
        await corpus.replace(s, source, item_id, chunks)


async def stored(db: Database, source: str = "articles") -> list[tuple[int, int]]:
    query = select(Chunk.item_id, Chunk.chunk_index).where(Chunk.source == source)
    async with db.read() as s:
        rows = (await s.execute(query.order_by(Chunk.item_id, Chunk.chunk_index))).all()
    return [(r.item_id, r.chunk_index) for r in rows]


def sections(*bodies: str) -> str:
    """One chunk per body: each is too long to merge with its neighbour."""
    return "\n".join(f"## S{i}\n{body} " + "word " * 300 for i, body in enumerate(bodies))


def embedded(llm: FakeLLM) -> list[list[str]]:
    return [[m.content for m in c.messages] for c in llm.calls if c.method == "embed"]


# --- writing --------------------------------------------------------------------------------------


async def test_shorter_version_drops_stale_chunks(db: Database) -> None:
    corpus = make(db)
    await store(corpus, db, "articles", 1, sections("a", "b", "c"))
    await store(corpus, db, "articles", 1, sections("a", "b"))
    assert await stored(db) == [(1, 0), (1, 1)]


async def test_other_items_and_sources_are_untouched(db: Database) -> None:
    corpus = make(db)
    await store(corpus, db, "articles", 1, sections("a", "b"))
    await store(corpus, db, "articles", 2, sections("a", "b"))
    await store(corpus, db, "pages", 1, "page")
    await store(corpus, db, "articles", 1, "short")
    assert await stored(db) == [(1, 0), (2, 0), (2, 1)]
    assert await stored(db, "pages") == [(1, 0)]


async def test_no_chunks_removes_the_item(db: Database) -> None:
    corpus = make(db)
    await store(corpus, db, "pages", 7, sections("a", "b"))
    await store(corpus, db, "pages", 7, "")
    assert await stored(db, "pages") == []


async def test_every_chunk_is_stored(db: Database) -> None:
    await store(make(db), db, "articles", 1, sections(*(f"n{i}" for i in range(60))))
    assert await stored(db) == [(1, i) for i in range(60)]


async def test_stored_text_carries_title_and_headings(db: Database) -> None:
    corpus = make(db)
    chunks = await corpus.embed("  Exam\n notice ", "# Exams\n## Dates\nLast date is 5 Nov")
    async with db.session() as s, s.begin():
        await corpus.replace(s, "articles", 1, chunks)
    async with db.read() as s:
        saved = (await s.execute(select(Chunk))).scalar_one()
    assert saved.content == "Exam notice\nExams > Dates\nLast date is 5 Nov"
    assert saved.headings == "Exams > Dates"
    assert saved.embedded_with == "voyage-4-large/1024"
    assert saved.tokens == 4


async def test_empty_title_and_headings_are_left_out(db: Database) -> None:
    [only] = await make(db).embed("", "body")
    assert only.content == "body"


async def test_failed_embedding_changes_nothing(db: Database) -> None:
    llm = make_llm()
    corpus = make(db, llm)
    await store(corpus, db, "articles", 1, sections("a", "b"))

    async def fail(*_a: object) -> Any:
        raise LLMQuotaError("out of quota")

    llm._embed_batch = fail  # type: ignore[method-assign]
    with pytest.raises(LLMQuotaError):
        await store(corpus, db, "articles", 1, "changed")
    assert await stored(db) == [(1, 0), (1, 1)]


async def test_uncommitted_chunks_roll_back_with_the_caller(db: Database) -> None:
    corpus = make(db)
    await store(corpus, db, "articles", 1, sections("a", "b"))
    chunks = await corpus.embed("T", "new")
    async with db.session() as s:
        await corpus.replace(s, "articles", 1, chunks)
        await s.rollback()  # e.g. the app's own row failed to save
    assert await stored(db) == [(1, 0), (1, 1)]
    assert await corpus.version() == 1


async def test_unknown_source_is_a_usage_error(db: Database) -> None:
    corpus = make(db)
    with pytest.raises(UsageError, match="nope"):
        await corpus.embed("T", "x", reuse=("nope", 1))
    async with db.session() as s:
        with pytest.raises(UsageError, match="nope"):
            await corpus.replace(s, "nope", 1, [])
    with pytest.raises(UsageError, match="nope"):
        await corpus.leading("nope", order_by=[], limit=1)


# --- embedding ------------------------------------------------------------------------------------


async def test_unchanged_chunks_are_not_embedded_again(db: Database) -> None:
    llm = make_llm()
    corpus = make(db, llm)
    await store(corpus, db, "articles", 1, sections("one", "two", "three"))
    await store(corpus, db, "articles", 1, sections("one", "changed", "three"))
    first, second = embedded(llm)
    assert len(first) == 3
    assert len(second) == 1
    assert "changed" in second[0]
    assert await stored(db) == [(1, 0), (1, 1), (1, 2)]


async def test_reused_vectors_are_the_stored_ones(db: Database) -> None:
    llm = make_llm()
    vector = [0.0] * (EMBED_DIM - 1) + [1.0]
    await add(db, row(1, "T\nsame", vector=vector))
    [only] = await make(db, llm).embed("T", "same", reuse=("articles", 1))
    assert list(only.embedding) == vector
    assert llm.calls == []


@pytest.mark.parametrize("model", [None, OTHER_MODEL])
async def test_vectors_of_another_model_are_not_reused(db: Database, model: str | None) -> None:
    llm = make_llm()
    await add(db, row(1, "T\nsame", model=model))
    await make(db, llm).embed("T", "same", reuse=("articles", 1))
    assert embedded(llm) == [["T\nsame"]]


async def test_repeated_text_is_embedded_once(db: Database) -> None:
    llm = make_llm()
    footer = "footer " * 200
    chunks = await make(db, llm).embed("T", f"{footer}\n\n{footer}")
    assert len(chunks) == 2
    assert len(embedded(llm)[0]) == 1
    assert chunks[0].embedding == chunks[1].embedding


async def test_wrong_vector_length_names_the_setting(db: Database) -> None:
    corpus = make(db, make_llm(llm_embed_dim=16))
    with pytest.raises(ConfigError, match="LLM_EMBED_DIM"):
        await corpus.embed("T", "body")
    with pytest.raises(ConfigError, match="LLM_EMBED_DIM"):
        await corpus.search("body")
    await add(db, row(1, "stale"))
    with pytest.raises(ConfigError, match="LLM_EMBED_DIM"):
        await corpus.reembed()


# --- searching ------------------------------------------------------------------------------------


async def test_search_returns_the_nearest_first_with_title_and_url(
    db: Database, app_tables: None
) -> None:
    llm = make_llm()
    corpus = make(db, llm)
    await add(db, article(1, "Fees"), Page(id=1, title=None, url="https://x/p/1"))
    await add(db, row(1, "hostel fees due friday"), row(1, "library hours", source="pages"))
    hits = await corpus.search("hostel fees", max_distance=2.0)
    assert [(h.source, h.item_id, h.title, h.url) for h in hits] == [
        ("articles", 1, "Fees", "https://x/a/1"),
        ("pages", 1, None, "https://x/p/1"),
    ]
    assert hits[0].text == "hostel fees due friday"
    assert (hits[0].chunk_index, hits[0].headings) == (0, "")
    assert 0 <= hits[0].distance < hits[1].distance
    assert llm.calls[-1].method == "embed"


async def test_search_applies_top_k_and_max_distance(db: Database, app_tables: None) -> None:
    corpus = make(db)
    await add(db, article(1), article(2), article(3))
    await add(db, row(1, "alpha beta"), row(2, "alpha gamma"), row(3, "quite unrelated words"))
    assert [h.item_id for h in await corpus.search("alpha beta", top_k=1)] == [1]
    assert [h.item_id for h in await corpus.search("alpha beta", max_distance=0.1)] == [1]
    assert [h.item_id for h in await corpus.search("alpha beta")] == [1, 2]  # default 0.75


def copies(db: Database) -> Corpus:
    """Articles of one date, and pages of one title, count as copies of one document."""
    day = func.to_char(Article.published, "YYYY-MM-DD")
    return make(
        db,
        articles=Source(Article.id, Article.title, Article.url, same=day),
        pages=Source(Page.id, Page.title, Page.url, same=Page.title),
    )


async def test_a_document_and_its_copies_give_each_passage_once(
    db: Database, app_tables: None
) -> None:
    day = date(2026, 1, 2)
    await add(db, *(article(n, published=day) for n in range(1, 8)), article(8), article(9))
    await add(db, Page(id=1, title="2026-01-02", url="https://x/p/1"))
    await add(db, row(1, "alpha beta"), *(row(n, "alpha beta x") for n in range(2, 8)))
    # A second passage, found in a copy only: it is kept, and credited to the first.
    await add(db, row(1, "alpha beta y z", source="pages", index=1))
    await add(db, row(8, "alpha gamma delta"), row(9, "alpha gamma delta"))

    hits = await copies(db).search("alpha beta", top_k=4, max_distance=2.0)

    # Items 8 and 9 fill the places of the copies; without a value they are copies of nothing.
    assert [(h.source, h.item_id, h.chunk_index) for h in hits[:2]] == [
        ("articles", 1, 0),
        ("articles", 1, 1),
    ]
    assert hits[1].text == "alpha beta y z"
    assert (hits[1].title, hits[1].url) == ("T", "https://x/a/1")
    assert {h.item_id for h in hits[2:]} == {8, 9}
    assert len(await copies(db).search("alpha beta", top_k=2, max_distance=2.0)) == 2
    plain = await make(db).search("alpha beta", top_k=4, max_distance=2.0)
    assert len({h.item_id for h in plain}) == 4  # as before where no source says `same`


async def test_leading_says_what_an_item_is_a_copy_of(db: Database, app_tables: None) -> None:
    await add(db, article(1, published=date(2026, 1, 2)), row(1, "alpha"))
    order = (Article.id.desc(),)
    [hit] = await copies(db).leading("articles", order_by=order, limit=5)
    [plain] = await make(db).leading("articles", order_by=order, limit=5)
    assert (hit.same, plain.same) == ("2026-01-02", None)


async def test_search_leaves_out_items_that_are_gone(db: Database, app_tables: None) -> None:
    await add(db, article(1))
    await add(db, row(1, "alpha"), row(2, "alpha"))
    assert [h.item_id for h in await make(db).search("alpha")] == [1]


async def test_search_skips_vectors_of_another_model(db: Database, app_tables: None) -> None:
    await add(db, article(1), article(2), article(3))
    await add(db, row(1, "alpha", model=None), row(2, "alpha", model=OTHER_MODEL), row(3, "alpha"))
    assert [h.item_id for h in await make(db).search("alpha")] == [3]


async def test_search_finds_a_few_rows_among_many_filtered_ones(
    db: Database, app_tables: None
) -> None:
    near = hashed_embedding("alpha", EMBED_DIM)
    noise = random.Random(0)
    others = []
    for i in range(300):  # nearer the query than any current row, but from another model
        vector = [x + noise.gauss(0, 0.02) for x in near]
        others.append(row(1000 + i, "x", model=OTHER_MODEL, vector=vector))
    await add(db, *others)
    await add(db, *(article(i) for i in range(1, 6)))
    await add(db, *(row(i, f"alpha beta{i} gamma{i}") for i in range(1, 6)))
    async with db.session() as s, s.begin():
        # A clean graph: inserted row by row beside what earlier tests rolled back, a few outlying
        # rows can end up with no link to them, which no scan setting would find.
        await s.execute(text("REINDEX INDEX chunk_embedding_idx"))
        # A table this small would be read whole; a large one goes through the vector index.
        for name in ("enable_seqscan", "enable_bitmapscan", "enable_sort"):
            await s.execute(text(f"SET LOCAL {name} = off"))
    hits = await make(db).search("alpha", max_distance=2.0)
    assert sorted(h.item_id for h in hits) == [1, 2, 3, 4, 5]


async def _iterative_scan(db: Database) -> str:
    async with db.session() as s:
        await s.execute(text("SELECT '[1]'::vector"))  # loads pgvector, which defines the setting
        return str(await s.scalar(text("SHOW hnsw.iterative_scan")))


async def test_search_leaves_no_setting_behind(db: Database, app_tables: None) -> None:
    assert await _iterative_scan(db) == "off"
    await make(db).search("alpha")
    assert await _iterative_scan(db) == "off"


async def test_leading_follows_the_given_order(db: Database, app_tables: None) -> None:
    await add(
        db,
        article(1, "old", date(2026, 1, 1)),
        article(2, "new", date(2026, 3, 1)),
        article(3, "undated"),
        article(4, "no chunks", date(2026, 4, 1)),
    )
    await add(db, row(1, "first", model=None), row(2, "second", model=OTHER_MODEL))
    await add(db, row(2, "not the opening", index=1), row(3, "third"))
    newest = [Article.published.desc().nulls_last()]
    hits = await make(db).leading("articles", order_by=newest, limit=10)
    assert [(h.item_id, h.text, h.title, h.distance) for h in hits] == [
        (2, "second", "new", 0.0),
        (1, "first", "old", 0.0),
        (3, "third", "undated", 0.0),
    ]
    assert hits[0].url == "https://x/a/2"
    assert [h.item_id for h in await make(db).leading("articles", order_by=newest, limit=1)] == [2]


# --- clearing, versions and re-embedding ----------------------------------------------------------


async def test_another_corpus_is_untouched(db: Database, app_tables: None) -> None:
    ours, theirs = make(db, articles=ARTICLES), make(db, pages=PAGES)
    await add(db, article(1), Page(id=1, title="P", url="u"))
    await add(db, row(1, "alpha"), row(1, "alpha", source="pages"))
    assert [h.source for h in await ours.search("alpha")] == ["articles"]
    async with db.session() as s, s.begin():
        await ours.clear(s)
    assert await stored(db) == []
    assert await stored(db, "pages") == [(1, 0)]
    assert [h.source for h in await theirs.search("alpha")] == ["pages"]


async def test_every_write_raises_the_version(db: Database) -> None:
    corpus = make(db)
    assert await corpus.version() == 0
    await store(corpus, db, "articles", 1, "a")
    assert await corpus.version() == 1
    async with db.session() as s, s.begin():
        await corpus.replace(s, "articles", 1, [])
    assert await corpus.version() == 2
    async with db.session() as s, s.begin():
        await corpus.clear(s)
    assert await corpus.version() == 3
    await add(db, row(1, "stale", model=None))
    assert await corpus.reembed() == 1
    assert await corpus.version() == 4
    async with db.session() as s:
        await corpus.replace(s, "articles", 1, [])
        await s.rollback()
    assert await corpus.version() == 4


class Flaky(FakeLLM):
    """Runs out of quota on the call numbered `fail_on`."""

    def __init__(self, fail_on: int) -> None:
        super().__init__()
        self.fail_on = fail_on

    async def _embed_batch(self, texts: list[str], task: Any) -> Any:
        self.fail_on -= 1
        if not self.fail_on:
            raise LLMQuotaError("out of quota")
        return await super()._embed_batch(texts, task)


async def _models(db: Database) -> list[str | None]:
    async with db.read() as s:
        return list((await s.scalars(select(Chunk.embedded_with).order_by(Chunk.id))).all())


async def test_reembed_resumes_after_a_failure(db: Database) -> None:
    await add(db, *(row(i, f"text {i}", model=None if i % 2 else OTHER_MODEL) for i in range(5)))
    await add(db, row(9, "elsewhere", source="other", model=None))
    with pytest.raises(LLMQuotaError):
        await make(db, Flaky(fail_on=2)).reembed(batch=2)
    current = "voyage-4-large/1024"
    assert await _models(db) == [current, current, OTHER_MODEL, None, OTHER_MODEL, None]
    llm = make_llm()
    assert await make(db, llm).reembed(batch=2) == 3
    assert embedded(llm) == [["text 2", "text 3"], ["text 4"]]
    assert await _models(db) == [current] * 5 + [None]
    assert await make(db, llm).reembed(batch=2) == 0


async def test_reembed_passes_over_text_too_large_to_embed(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await add(db, row(1, "small", model=None), row(2, "large " * 100, model=None))
    await add(db, row(3, "little", model=None))
    llm = make_llm(llm_budget_embedding=50)
    corpus = make(db, llm)
    assert await corpus.reembed() == 2
    current = "voyage-4-large/1024"
    assert await _models(db) == [current, None, current]
    assert any("too large" in r.getMessage() for r in caplog.records)
    version = await corpus.version()
    assert await corpus.reembed() == 0
    assert await corpus.version() == version  # nothing was written


async def test_reembed_does_not_give_changed_text_a_stale_vector(db: Database) -> None:
    await add(db, row(1, "before", model=None), row(2, "kept", model=None))

    class Meanwhile(FakeLLM):
        async def _embed_batch(self, texts: list[str], task: Any) -> Any:
            async with db.session() as s, s.begin():
                await s.execute(text("UPDATE chunk SET content = 'after' WHERE item_id = 1"))
            return await super()._embed_batch(texts, task)

    assert await make(db, Meanwhile()).reembed() == 1
    assert await _models(db) == [None, "voyage-4-large/1024"]


@pytest.fixture
async def pooled(engine: object, db_url: str) -> AsyncIterator[Database]:
    """Real connections that really commit: use names of your own and delete what you add."""
    database = Database.from_settings(DbSettings(), url=db_url)
    yield database
    await database.dispose()


async def test_a_search_width_is_set_for_the_search_alone(pooled: Database) -> None:
    async def width() -> str:
        async with pooled.session() as s:
            await s.execute(text("SELECT '[1]'::vector"))
            return str(await s.scalar(text("SHOW hnsw.ef_search")))

    assert pooled.engine is not None
    async with pooled.engine.begin() as conn:
        await conn.run_sync(AppBase.metadata.create_all)
    ran: list[tuple[str, Any]] = []
    event.listen(
        pooled.engine.sync_engine,
        "before_cursor_execute",
        lambda conn, cursor, statement, parameters, *rest: ran.append((statement, parameters)),
    )
    try:
        await make(pooled).search("alpha")
        assert not any("hnsw.ef_search" in statement for statement, _ in ran)
        wide = Corpus(
            pooled,
            make_llm(),
            name="docs",
            sources={"articles": ARTICLES},
            settings=RetrievalSettings(_env_file=None),
            search_width=321,
        )
        await wide.search("alpha")
        [parameters] = [given for statement, given in ran if "hnsw.ef_search" in statement]
        assert "321" in parameters
        assert await width() == "40"
    finally:
        async with pooled.engine.begin() as conn:
            await conn.run_sync(AppBase.metadata.drop_all)


@pytest.mark.parametrize("width", [0, 1001])
def test_a_search_width_the_index_cannot_take_is_refused(db: Database, width: int) -> None:
    with pytest.raises(UsageError):
        Corpus(
            db,
            make_llm(),
            name="docs",
            sources={"articles": ARTICLES},
            settings=RetrievalSettings(_env_file=None),
            search_width=width,
        )


async def test_search_on_a_pool_leaves_no_setting_behind(pooled: Database) -> None:
    assert pooled.engine is not None
    async with pooled.engine.begin() as conn:
        await conn.run_sync(AppBase.metadata.create_all)
    try:
        assert await _iterative_scan(pooled) == "off"
        await make(pooled).search("alpha")
        # The pool hands out the connection returned last: the one the search used.
        assert await _iterative_scan(pooled) == "off"
    finally:
        async with pooled.engine.begin() as conn:
            await conn.run_sync(AppBase.metadata.drop_all)


async def test_version_counts_two_writers(pooled: Database) -> None:
    name = f"test_{uuid.uuid4().hex}"
    corpus = Corpus(
        pooled,
        make_llm(),
        name=name,
        sources={name: ARTICLES},
        settings=RetrievalSettings(_env_file=None),
    )
    try:
        chunks = await corpus.embed("T", "body")
        async with pooled.session() as first, pooled.session() as second:
            await corpus.replace(first, name, 1, chunks)

            async def other() -> None:
                await corpus.replace(second, name, 1, chunks)  # the same item, at the same time
                await second.commit()

            waiting = asyncio.create_task(other())
            done, _ = await asyncio.wait({waiting}, timeout=0.2)
            assert not done  # it waits for the first writer, so neither count is lost
            await first.commit()
            await waiting
        assert await corpus.version() == 2
        async with pooled.read() as s:
            count = select(func.count()).select_from(Chunk).where(Chunk.source == name)
            assert await s.scalar(count) == 1
    finally:
        async with pooled.session() as s, s.begin():
            await corpus.clear(s)
            await s.execute(delete(CorpusVersion).where(CorpusVersion.name == name))


# --- rebuilding the index -------------------------------------------------------------------------


async def _index_file(db: Database) -> int:
    async with db.read() as s:
        query = "SELECT pg_relation_filenode('chunk_embedding_idx')"
        return int(str(await s.scalar(text(query))))


async def test_search_works_after_the_index_is_rebuilt(db: Database, app_tables: None) -> None:
    corpus = make(db, articles=ARTICLES)
    await add(db, article(1), article(2))
    await add(db, row(1, "alpha"), row(2, "beta"))
    before = await _index_file(db)
    await corpus.reindex()
    assert await _index_file(db) != before
    assert [h.item_id for h in await corpus.search("beta", top_k=1)] == [2]


async def test_reindex_is_not_cut_off_by_the_statement_timeout(db: Database) -> None:
    rng = random.Random(1)
    await add(
        db, *(row(i, f"c{i}", vector=[rng.random() for _ in range(EMBED_DIM)]) for i in range(1000))
    )
    async with db.session() as s, s.begin():
        await s.execute(text("SET LOCAL statement_timeout = '50ms'"))
    await make(db).reindex()


async def test_reindex_leaves_no_setting_behind(pooled: Database) -> None:
    async def timeout() -> str:
        async with pooled.read() as s:
            return str(await s.scalar(text("SHOW statement_timeout")))

    async with pooled.session() as s, s.begin():
        await s.execute(text("SET statement_timeout = '37s'"))
    await make(pooled).reindex()
    assert await timeout() == "37s"


# --- settings and migrations ----------------------------------------------------------------------


def test_retrieval_settings_are_part_of_the_app_settings() -> None:
    s = Settings(_env_file=None)
    assert (s.chunk_max_tokens, s.rag_top_k, s.rag_max_distance) == (512, 8, 0.75)
    assert (s.rag_temperature, s.rag_max_output_tokens, s.answer_cache_ttl_s) == (0.2, 1024, 86_400)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("chunk_max_tokens", 0),
        ("rag_top_k", 0),
        ("rag_max_distance", -0.1),
        ("rag_max_distance", 2.1),
        ("rag_temperature", -0.1),
        ("rag_max_output_tokens", 0),
        ("answer_cache_ttl_s", -1),
    ],
)
def test_unusable_retrieval_settings_are_refused(name: str, value: float) -> None:
    with pytest.raises(ValidationError, match=name):
        RetrievalSettings(_env_file=None, **{name: value})


async def _index(conn: AsyncConnection) -> str:
    query = "SELECT indexdef FROM pg_indexes WHERE indexname = 'chunk_embedding_idx'"
    return str(await conn.scalar(text(query)))


async def test_wider_vectors_do_not_drop_rows(fresh_url: str, fresh: AsyncConnection) -> None:
    config = Config(migrate.ALEMBIC_INI)
    config.attributes["url"] = fresh_url
    await asyncio.to_thread(command.upgrade, config, "0006")
    await fresh.execute(
        text(
            "INSERT INTO chunk (source, item_id, chunk_index, content, headings, embedding)"
            " VALUES ('pages', 1, 0, 'old', '', array_fill(1, ARRAY[768])::vector)"
        )
    )
    with pytest.raises(DBAPIError, match="dimensions"):
        await asyncio.to_thread(migrate.upgrade, fresh_url)
    assert await fresh.scalar(text("SELECT content FROM chunk")) == "old"
    await fresh.execute(text("DELETE FROM chunk"))
    await asyncio.to_thread(migrate.upgrade, fresh_url)
    assert await has_row_level_security(fresh, "corpus_version")
    assert await fresh.run_sync(schema_differences) == []


async def test_migration_builds_the_vector_index(fresh_url: str, fresh: AsyncConnection) -> None:
    await fresh.execute(text("DROP EXTENSION vector"))  # the migration creates it itself
    await asyncio.to_thread(migrate.upgrade, fresh_url)
    assert "USING hnsw (embedding vector_cosine_ops)" in await _index(fresh)
    assert await has_row_level_security(fresh, "chunk")
    inserted = await fresh.scalar(
        text(
            "INSERT INTO chunk (source, item_id, chunk_index, content, headings, embedding)"
            " VALUES ('pages', 1, 0, 'new', '', array_fill(1, ARRAY[1024])::vector) RETURNING id"
        )
    )
    assert inserted == 1


async def test_a_search_can_be_kept_to_some_items(db: Database, app_tables: None) -> None:
    corpus = make(db)
    old, new = date(2025, 1, 1), date(2026, 1, 1)
    await add(
        db,
        Article(id=1, title="Old", url="https://x/1", published=old),
        Article(id=2, title="New", url="https://x/2", published=new),
        Page(id=2, title="Page", url="https://x/p"),
    )
    for source, item, words in (
        ("articles", 1, "alpha beta"),
        ("articles", 2, "alpha beta gamma delta"),
        ("pages", 2, "alpha beta"),
    ):
        chunks = await corpus.embed("", words)
        async with db.session() as s, s.begin():
            await corpus.replace(s, source, item, chunks)
    recent = ("articles", Article.published >= new)
    [found] = await corpus.search("alpha beta", among=recent, max_distance=2)
    assert (found.source, found.item_id, found.title, found.url) == (
        "articles",
        2,
        "New",
        "https://x/2",
    )
    assert found.distance > 0
    assert await corpus.search("alpha beta", among=recent, max_distance=0.0001) == []
    every = ("articles", Article.id > 0)
    assert [h.item_id for h in await corpus.search("alpha beta", among=every, max_distance=2)] == [
        1,
        2,
    ]
    with pytest.raises(UsageError):
        await corpus.search("alpha beta", among=("nope", Article.id > 0))
