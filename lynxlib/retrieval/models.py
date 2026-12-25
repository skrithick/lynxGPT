"""The tables of the vector store."""

from __future__ import annotations

from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from lynxlib.db import Base

# The width of the stored vectors. Changing it takes a migration.
EMBED_DIM = 1024


class Chunk(Base):
    """One embedded piece of an item's text; `source` names the table that `item_id` is in."""

    __tablename__ = "chunk"
    __table_args__ = (
        UniqueConstraint("source", "item_id", "chunk_index", name="uq_chunk"),
        Index(
            "chunk_embedding_idx",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String)
    item_id: Mapped[int] = mapped_column(Integer)
    chunk_index: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(String)
    headings: Mapped[str] = mapped_column(String)
    tokens: Mapped[int | None] = mapped_column(Integer)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBED_DIM))
    # The vector space of `embedding` (`LLMClient.embed_id`); unknown for older rows.
    embedded_with: Mapped[str | None] = mapped_column(String)


class CorpusVersion(Base):
    """Counts the writes to a corpus, so that answers cached before one are not used after it."""

    __tablename__ = "corpus_version"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger)
