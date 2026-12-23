"""NITT app tables

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Supabase only: browsers, which use the roles `anon` and `authenticated`, may read a few columns
# of `notice` and be told of new rows. Repeatable: a database may have been set up by hand.
BROWSER_ACCESS = """
DO $$
BEGIN
    IF (SELECT count(*) FROM pg_roles WHERE rolname IN ('anon', 'authenticated')) < 2 THEN
        RETURN;
    END IF;

    REVOKE ALL ON public.noticeversion, public.sitepage, public.notice FROM anon, authenticated;
    GRANT SELECT (id, title, canonical_url, published_at, first_seen_at)
        ON public.notice TO anon, authenticated;
    DROP POLICY IF EXISTS "notices are public" ON public.notice;
    CREATE POLICY "notices are public" ON public.notice
        FOR SELECT TO anon, authenticated USING (true);

    IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime')
        AND NOT EXISTS (
            SELECT 1 FROM pg_publication_tables
            WHERE pubname = 'supabase_realtime' AND schemaname = 'public' AND tablename = 'notice'
        )
    THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE public.notice;
    END IF;
END $$
"""


def upgrade() -> None:
    # Only if missing: the earlier backend made these tables, and they hold rows.
    op.create_table(
        "notice",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("canonical_url", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("current_hash", sa.String(), nullable=False),
        sa.Column("version_count", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_notice_canonical_url", "notice", ["canonical_url"], unique=True, if_not_exists=True
    )
    op.create_table(
        "noticeversion",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("notice_id", sa.Integer(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("raw_snapshot_key", sa.String(), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["notice_id"], ["notice.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("notice_id", "version_no", name="uq_notice_version"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_noticeversion_notice_id", "noticeversion", ["notice_id"], if_not_exists=True
    )
    op.create_table(
        "sitepage",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=True),
        sa.Column("content_type", sa.String(), nullable=False),
        sa.Column("snapshot_key", sa.String(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("last_scraped_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index("ix_sitepage_url", "sitepage", ["url"], unique=True, if_not_exists=True)
    # As in 0001: without a policy, Supabase's HTTP API cannot read them.
    for table in ("notice", "noticeversion", "sitepage"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(BROWSER_ACCESS)


def downgrade() -> None:
    """Nothing: the tables and their rows may be older than this migration."""
