"""Vector store tables

Revision ID: 0002
Revises: 0001
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Searching needs `hnsw.iterative_scan`, new in pgvector 0.8. An older one is updated if the server
# has a newer version installed; a current one is left alone, as updating takes ownership of it.
REQUIRE_PGVECTOR = """
DO $$
DECLARE
    found text;
BEGIN
    SELECT extversion INTO found FROM pg_extension WHERE extname = 'vector';
    IF string_to_array(found, '.')::int[] < ARRAY[0, 8] THEN
        ALTER EXTENSION vector UPDATE;
        SELECT extversion INTO found FROM pg_extension WHERE extname = 'vector';
        IF string_to_array(found, '.')::int[] < ARRAY[0, 8] THEN
            RAISE EXCEPTION 'pgvector 0.8 or newer is needed, this server has %', found;
        END IF;
    END IF;
END $$
"""


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(REQUIRE_PGVECTOR)
    # Only if missing: a database may hold the chunks already.
    op.create_table(
        "chunk",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.String(), nullable=False),
        sa.Column("headings", sa.String(), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=True),
        sa.Column("embedding", Vector(768), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source", "item_id", "chunk_index", name="uq_chunk"),
        if_not_exists=True,
    )
    op.add_column(
        "chunk", sa.Column("embedded_with", sa.String(), nullable=True), if_not_exists=True
    )
    op.create_index(
        "chunk_embedding_idx",
        "chunk",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
        if_not_exists=True,
    )
    op.create_table(
        "corpus_version",
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("name"),
        if_not_exists=True,
    )
    # As in 0001: no policy, so Supabase's HTTP API cannot read them.
    for table in ("chunk", "corpus_version"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_table("corpus_version")
    op.drop_column("chunk", "embedded_with")  # `chunk` itself may be older than these migrations
