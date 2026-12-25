"""Titles and levels are read by themselves, into job_labels, and no longer kept with a text

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = ("title", "level")


def upgrade() -> None:
    for name in COLUMNS:
        op.drop_column("job_texts", name)


def downgrade() -> None:
    for name in COLUMNS:
        op.execute(f"ALTER TABLE job_texts ADD COLUMN {name} text")
