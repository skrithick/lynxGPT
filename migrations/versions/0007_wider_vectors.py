"""Vectors of 1024 numbers

Revision ID: 0007
Revises: 0006

For databases that hold no chunks yet. Vectors cannot be converted to another size, so on a table
with rows this fails and changes nothing.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _resize(size: int) -> None:
    op.drop_index("chunk_embedding_idx", table_name="chunk")
    op.alter_column("chunk", "embedding", type_=Vector(size), existing_nullable=False)
    op.create_index(
        "chunk_embedding_idx",
        "chunk",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    # Never filled. A new column does not rewrite the table, which is a large one.
    op.drop_column("jobs", "embedding")
    op.add_column("jobs", sa.Column("embedding", Vector(size)))


def upgrade() -> None:
    _resize(1024)


def downgrade() -> None:
    _resize(768)
