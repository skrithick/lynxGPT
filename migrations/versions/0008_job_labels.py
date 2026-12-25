"""What the model reads of a job's title, place, employer and posting date

`posted_at` becomes the site's own words, `posted_text`: the days that were stored are kept.

Revision ID: 0008
Revises: 0007
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = {"title": "text", "level": "text", "fresher": "boolean"}


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS job_labels (
            kind text NOT NULL,
            raw text NOT NULL,
            answer jsonb NOT NULL,
            created_at timestamptz NOT NULL,
            CONSTRAINT pk_job_labels PRIMARY KEY (kind, raw)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_job_labels_created ON job_labels (created_at)")
    # No policies: Supabase's public REST key reads nothing, and the owner is unaffected.
    op.execute("ALTER TABLE job_labels ENABLE ROW LEVEL SECURITY")
    for name, kind in COLUMNS.items():
        op.execute(f"ALTER TABLE job_texts ADD COLUMN IF NOT EXISTS {name} {kind}")
    # Tables made from the models have it already, as in the earlier migrations.
    if "posted_text" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("jobs")}:
        return
    # This rewrites the table: on a full one it takes as much room again for a moment.
    op.execute(
        "ALTER TABLE jobs ALTER COLUMN posted_at TYPE text"
        " USING to_char(posted_at AT TIME ZONE 'UTC', 'YYYY-MM-DD')"
    )
    op.execute("ALTER TABLE jobs RENAME COLUMN posted_at TO posted_text")


def downgrade() -> None:
    op.execute("ALTER TABLE jobs RENAME COLUMN posted_text TO posted_at")
    # The site's own words are no date: only days survive.
    op.execute(
        "ALTER TABLE jobs ALTER COLUMN posted_at TYPE timestamptz USING CASE"
        " WHEN posted_at ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'"
        " THEN CAST(posted_at || ' 00:00+00' AS timestamptz) END"
    )
    for name in COLUMNS:
        op.drop_column("job_texts", name)
    op.drop_table("job_labels")
