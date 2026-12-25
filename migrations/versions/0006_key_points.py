"""The key points of a job's text, shown before the full text

Revision ID: 0006
Revises: 0005
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = ("key_duties", "key_needs")


def upgrade() -> None:
    for name in COLUMNS:
        op.execute(f"ALTER TABLE job_texts ADD COLUMN IF NOT EXISTS {name} text[]")


def downgrade() -> None:
    for name in COLUMNS:
        op.drop_column("job_texts", name)
