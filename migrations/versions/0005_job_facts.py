"""What a job's text says for the filters: degree, branch, benefits, shift, closing date and more

Revision ID: 0005
Revises: 0004
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = {
    "degree": "text CONSTRAINT ck_job_texts_degree"
    " CHECK (degree IN ('school', 'diploma', 'bachelors', 'masters', 'phd'))",
    "branches": "text[]",
    "benefits": "text[]",
    "shift": "text CONSTRAINT ck_job_texts_shift"
    " CHECK (shift IN ('day', 'evening', 'night', 'rotating'))",
    "travel": "boolean",
    "relocation": "boolean",
    "cgpa_min": "numeric(4, 2)",
    "marks_min": "numeric(4, 1)",
    "grad_years": "smallint[]",
    "walk_in": "boolean",
    "women": "boolean",
    "closes_on": "date",
    "industry": "text",
}


def upgrade() -> None:
    # All may be null and have no default, so no stored row is rewritten.
    for name, kind in COLUMNS.items():
        op.execute(f"ALTER TABLE job_texts ADD COLUMN IF NOT EXISTS {name} {kind}")


def downgrade() -> None:
    for name in COLUMNS:
        op.drop_column("job_texts", name)
