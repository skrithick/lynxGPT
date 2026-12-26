"""What a person has read of the notifications of the website

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS inbox_marks (
            user_id integer NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            source text NOT NULL,
            read_to timestamptz,
            read_ids text[] NOT NULL DEFAULT '{}',
            PRIMARY KEY (user_id, source)
        )
    """)
    # No policies: Supabase's public REST key reads nothing, and the owner is unaffected.
    op.execute("ALTER TABLE inbox_marks ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_table("inbox_marks")
