"""The vector store: an app's items, cut into embedded chunks and searched by meaning.

Vectors of different models are never compared: each row records the `embed_id` it was embedded
with, and only rows of the current one are searched or reused.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Label,
    Select,
    and_,
    delete,
    func,
    null,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from lynxlib.core.errors import ConfigError, LLMBudgetError, UsageError
from lynxlib.core.log import get_logger
from lynxlib.core.timing import Stopwatch
from lynxlib.db import Database
from lynxlib.llm import LLMClient
from lynxlib.llm.types import EmbedTask
from lynxlib.retrieval.chunk import TextChunk, chunk_text
from lynxlib.retrieval.models import EMBED_DIM, Chunk, CorpusVersion
from lynxlib.retrieval.settings import RetrievalSettings

log = get_logger("retrieval")


@dataclass(frozen=True)
class Source:
    """Where one kind of item lives: the id, title and URL columns of an app's table.

    Items with an equal `same`, of any source, are copies of one document: a search gives each of
    its passages once. NULL is a copy of nothing.
    """

    id: InstrumentedAttribute[Any]
    title: InstrumentedAttribute[Any]
    url: InstrumentedAttribute[Any]
    same: ColumnElement[Any] | None = None


@dataclass(frozen=True)
class EmbeddedChunk:
    """A chunk ready to be stored."""

    content: str
    headings: str
    tokens: int
    embedding: Sequence[float]
    embedded_with: str


@dataclass(frozen=True)
class Hit:
    source: str
    item_id: int
    chunk_index: int
    text: str
    headings: str
    distance: float  # cosine distance to the query; 0 where nothing was compared
    title: str | None
    url: str | None
    same: Any = field(default=None, compare=False)  # the item's `Source.same`


def without_copies(hits: Iterable[Hit]) -> list[Hit]:
    """Each passage once, the first of it. All that is found of a document and its copies is
    credited to the copy that comes first, so that it is cited as one source."""
    first: dict[Any, Hit] = {}
    kept: dict[tuple[Any, ...], Hit] = {}
    for found in hits:
        hit = found
        if hit.same is not None:
            lead = first.setdefault(hit.same, hit)
            hit = replace(
                hit, source=lead.source, item_id=lead.item_id, title=lead.title, url=lead.url
            )
        kept.setdefault((hit.source, hit.item_id, hit.chunk_index), hit)
    return list(kept.values())


# The index filters only after picking its nearest rows; without this setting, rows of another model
# or corpus could use up every pick and leave few hits or none. As a subquery that names no column
# it runs once, before the scan starts, and it ends with the statement. So a search is a single
# round trip, where SET LOCAL needs a transaction around it: four.
_ITERATIVE_SCAN = text(
    "(SELECT set_config('hnsw.iterative_scan', 'strict_order', true)) IS NOT NULL"
)
_SEARCH_WIDTH = text("(SELECT set_config('hnsw.ef_search', :search_width, true)) IS NOT NULL")


def _contextualize(title: str, headings: str, chunk: TextChunk) -> str:
    """Prefix a chunk with its title and headings, so it still says what it is about once apart
    from the rest of the page. This is what gets embedded, and shown to the model."""
    return "\n".join(part for part in (title, headings, chunk.text) if part)


class Corpus:
    """The chunks of the items in `sources`.

    Writes go into the caller's transaction and raise the corpus's version. Raising it locks the
    version row first, so writers of one corpus take turns until they commit. Only that row is
    taken in turns: an app that writes rows of its own alongside must run one writing command at
    a time.

    `search_width` (1 to 1000) is how many near rows the vector index looks at in a search, where
    the server's default is 40. Of many thousands of chunks the index can then miss the nearest: a
    larger width finds more of them, and reads more.
    """

    def __init__(
        self,
        db: Database,
        llm: LLMClient,
        *,
        name: str,
        sources: Mapping[str, Source],
        settings: RetrievalSettings,
        search_width: int | None = None,
    ) -> None:
        if search_width is not None and not 1 <= search_width <= 1000:
            raise UsageError(f"search_width must be 1 to 1000, not {search_width}")
        self._db = db
        self._llm = llm
        self._name = name
        self._sources = dict(sources)
        self._settings = settings
        self._scan = [_ITERATIVE_SCAN]
        if search_width is not None:
            width = _SEARCH_WIDTH.bindparams(search_width=str(search_width))
            self._scan.append(width)

    @property
    def name(self) -> str:
        return self._name

    def _source(self, name: str) -> Source:
        if name not in self._sources:
            known = ", ".join(self._sources)
            raise UsageError(f"unknown source {name!r}; this corpus has: {known}")
        return self._sources[name]

    async def _vectors(
        self, texts: Sequence[str], task: EmbedTask = "document"
    ) -> list[list[float]]:
        vectors = await self._llm.embed(texts, task=task)
        for vector in vectors:
            if len(vector) != EMBED_DIM:
                raise ConfigError(
                    f"the embedding model returned {len(vector)} numbers but the table holds "
                    f"{EMBED_DIM}; set LLM_EMBED_DIM={EMBED_DIM}"
                )
        return vectors

    async def embed(
        self, title: str, markdown: str, *, reuse: tuple[str, int] | None = None
    ) -> list[EmbeddedChunk]:
        """Chunk and embed an item's text, ready for `replace`. Call it outside any transaction.

        `reuse` names the item being replaced: a chunk whose stored text is unchanged keeps its
        vector, and only the rest are sent to the model.
        """
        title = " ".join(title.split())
        chunks = chunk_text(markdown, max_tokens=self._settings.chunk_max_tokens)
        headings = [" > ".join(c.headings) for c in chunks]
        texts = [_contextualize(title, h, c) for h, c in zip(headings, chunks, strict=True)]
        model = self._llm.embed_id
        vectors: dict[str, Sequence[float]] = {}
        if reuse is not None:
            source, item_id = reuse
            self._source(source)
            stored = select(Chunk.content, Chunk.embedding).where(
                Chunk.source == source, Chunk.item_id == item_id, Chunk.embedded_with == model
            )
            async with self._db.read() as s:
                vectors = {row.content: row.embedding for row in await s.execute(stored)}
        missing = [t for t in dict.fromkeys(texts) if t not in vectors]
        vectors.update(zip(missing, await self._vectors(missing), strict=True))
        return [
            EmbeddedChunk(t, h, c.tokens, vectors[t], model)
            for t, h, c in zip(texts, headings, chunks, strict=True)
        ]

    async def _raise_version(self, session: AsyncSession) -> None:
        upsert = insert(CorpusVersion).values(name=self._name, version=1)
        await session.execute(
            upsert.on_conflict_do_update(
                index_elements=[CorpusVersion.name],
                set_={"version": CorpusVersion.version + 1},
            )
        )

    async def replace(
        self,
        session: AsyncSession,
        source: str,
        item_id: int,
        chunks: Sequence[EmbeddedChunk],
    ) -> None:
        """Swap the item's chunks for `chunks`; none removes the item."""
        self._source(source)
        # First, so that a second writer of this item waits here and then sees our rows.
        await self._raise_version(session)
        await session.execute(delete(Chunk).where(Chunk.source == source, Chunk.item_id == item_id))
        if chunks:
            await session.execute(
                insert(Chunk),
                [
                    {
                        "source": source,
                        "item_id": item_id,
                        "chunk_index": i,
                        "content": c.content,
                        "headings": c.headings,
                        "tokens": c.tokens,
                        "embedding": c.embedding,
                        "embedded_with": c.embedded_with,
                    }
                    for i, c in enumerate(chunks)
                ],
            )

    async def clear(self, session: AsyncSession) -> None:
        """Remove the chunks of this corpus's sources."""
        await self._raise_version(session)
        await session.execute(delete(Chunk).where(Chunk.source.in_(self._sources)))

    async def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
        max_distance: float | None = None,
        watch: Stopwatch | None = None,
        among: tuple[str, ColumnElement[bool]] | None = None,
    ) -> list[Hit]:
        """The chunks closest in meaning to `query`, nearest first.

        `among` names a source and a condition on its table, and only those items are searched,
        each compared without the index: nothing is missed, but keep it to some thousand chunks.
        `watch` times the steps `embed` (the query's vector) and `search` (the database).
        """
        watch = watch or Stopwatch()
        top_k = self._settings.rag_top_k if top_k is None else top_k
        if max_distance is None:
            max_distance = self._settings.rag_max_distance
        with watch.step("embed"):
            [vector] = await self._vectors([query], "query")
        distance = Chunk.embedding.cosine_distance(vector).label("distance")
        with watch.step("search"):
            async with self._db.read() as s:
                limit = top_k
                while True:
                    statement = (
                        self._nearest(distance, limit, max_distance)
                        if among is None
                        else self._nearest_among(*among, distance, limit, max_distance)
                    )
                    rows = (await s.execute(statement)).all()
                    hits = without_copies(
                        Hit(
                            r.source,
                            r.item_id,
                            r.chunk_index,
                            r.content,
                            r.headings,
                            float(r.distance),
                            r.title,
                            r.url,
                            r.same,
                        )
                        for r in rows
                    )
                    # Copies took up places, and there may be more to fill them with.
                    if len(hits) >= top_k or len(rows) < limit:
                        return hits[:top_k]
                    limit *= 4

    def _nearest(
        self, distance: Label[Any], limit: int, max_distance: float
    ) -> Select[tuple[Any, ...]]:
        """The `limit` nearest chunks, less those too far or without an item."""
        # The nearest rows come off the index first; only those few are joined to their items.
        top = (
            select(
                Chunk.source,
                Chunk.item_id,
                Chunk.chunk_index,
                Chunk.content,
                Chunk.headings,
                distance,
            )
            .where(
                Chunk.source.in_(self._sources),
                Chunk.embedded_with == self._llm.embed_id,
                *self._scan,
            )
            .order_by(distance)
            .limit(limit)
            .subquery()
        )
        sources = self._sources.values()
        statement = select(
            top,
            func.coalesce(*(s.title for s in sources)).label("title"),
            func.coalesce(*(s.url for s in sources)).label("url"),
            func.coalesce(*(null() if s.same is None else s.same for s in sources)).label("same"),
        )
        for name, source in self._sources.items():
            statement = statement.outerjoin(
                source.id.class_, and_(top.c.source == name, source.id == top.c.item_id)
            )
        return statement.where(
            top.c.distance <= max_distance,
            func.coalesce(*(s.id for s in sources)).is_not(None),  # the item is still there
        ).order_by(top.c.distance)

    def _nearest_among(
        self,
        source: str,
        condition: ColumnElement[bool],
        distance: Label[Any],
        limit: int,
        max_distance: float,
    ) -> Select[tuple[Any, ...]]:
        """`_nearest` of the items of `source` that meet `condition`."""
        table = self._source(source)
        # Materialized, or the database may walk the whole index to find these few.
        near = (
            select(
                Chunk.source,
                Chunk.item_id,
                Chunk.chunk_index,
                Chunk.content,
                Chunk.headings,
                distance,
                table.title.label("title"),
                table.url.label("url"),
                (null() if table.same is None else table.same).label("same"),
            )
            .join(table.id.class_, and_(Chunk.source == source, Chunk.item_id == table.id))
            .where(Chunk.embedded_with == self._llm.embed_id, condition)
            .cte("near")
            .prefix_with("MATERIALIZED")
        )
        return (
            select(near)
            .where(near.c.distance <= max_distance)
            .order_by(near.c.distance)
            .limit(limit)
        )

    async def leading(
        self, source: str, *, order_by: Sequence[ColumnElement[Any]], limit: int
    ) -> list[Hit]:
        """The opening chunk of the first items in that order, e.g. the newest ones.

        Similarity search cannot answer "what is the latest?". Nothing is compared, so rows of
        every model count.
        """
        table = self._source(source)
        statement = (
            select(
                Chunk.item_id,
                Chunk.content,
                Chunk.headings,
                table.title.label("title"),
                table.url.label("url"),
                (null() if table.same is None else table.same).label("same"),
            )
            .join(
                table.id.class_,
                and_(Chunk.source == source, Chunk.item_id == table.id, Chunk.chunk_index == 0),
            )
            .order_by(*order_by)
            .limit(limit)
        )
        async with self._db.read() as s:
            rows = (await s.execute(statement)).all()
        return [
            Hit(source, r.item_id, 0, r.content, r.headings, 0.0, r.title, r.url, r.same)
            for r in rows
        ]

    async def version(self) -> int:
        """How many times the corpus has been written; 0 if never."""
        query = select(CorpusVersion.version).where(CorpusVersion.name == self._name)
        async with self._db.read() as s:
            return await s.scalar(query) or 0

    async def reindex(self) -> None:
        """Rebuild the vector index, which all corpora share. Searches wait while it runs."""
        async with self._db.session() as s, s.begin():
            # Building takes longer than a hosted database allows one statement.
            await s.execute(text("SET LOCAL statement_timeout = 0"))
            await s.execute(text("REINDEX INDEX chunk_embedding_idx"))

    async def reembed(self, *, batch: int = 50) -> int:
        """Embed again the stored text whose vector is from another model; return how many.

        Each batch is committed on its own, so a run that stops partway resumes where it ended.
        Text too large for the embedding budget is logged and keeps its old vector.
        """
        model = self._llm.embed_id
        stale = select(Chunk.id, Chunk.content).where(
            Chunk.source.in_(self._sources), Chunk.embedded_with.is_distinct_from(model)
        )
        done = last = 0
        while True:
            # Onwards by id, so a row that keeps changing is passed over, not retried forever.
            query = stale.where(Chunk.id > last).order_by(Chunk.id).limit(batch)
            async with self._db.read() as s:
                rows = (await s.execute(query)).all()
            if not rows:
                return done
            try:
                vectors = await self._vectors([r.content for r in rows])
                embedded = list(zip(rows, vectors, strict=True))
            except LLMBudgetError:
                embedded = await self._vectors_that_fit(rows)
            last = rows[-1].id
            if not embedded:
                continue
            async with self._db.session() as s, s.begin():
                await self._raise_version(s)
                for row, vector in embedded:
                    # Not if the row was replaced or edited while its old text was being embedded.
                    changed = await s.execute(
                        update(Chunk)
                        .where(Chunk.id == row.id, Chunk.content == row.content)
                        .values(embedding=vector, embedded_with=model)
                        .returning(Chunk.id)
                    )
                    done += len(changed.all())

    async def _vectors_that_fit(self, rows: Sequence[Any]) -> list[tuple[Any, list[float]]]:
        """Each row with its vector, embedded one by one; those over the budget are left out."""
        embedded = []
        for row in rows:
            try:
                [vector] = await self._vectors([row.content])
            except LLMBudgetError as exc:
                log.warning(
                    "retrieval.reembed_skipped",
                    "A stored chunk is too large to embed",
                    chunk_id=row.id,
                    error=exc.message,
                )
            else:
                embedded.append((row, vector))
        return embedded
