"""The jobs app, and the library's tables for sites, scripts, runs, reviews, accounts and alerts

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql as pg

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "sites", "scraper_versions", "scrape_runs", "review_items", "users", "sessions",
    "saved_searches", "digest_log", "job_sites", "job_texts", "jobs", "job_changes",
)  # fmt: skip
TS = sa.DateTime(timezone=True)


def _table(name: str, *parts: Any) -> None:
    op.create_table(name, *parts, if_not_exists=True)


def _index(name: str, table: str, columns: list[Any], **options: Any) -> None:
    op.create_index(name, table, columns, if_not_exists=True, **options)


def _id() -> sa.Column[int]:
    return sa.Column("id", sa.Integer(), primary_key=True)


def _ref(name: str, target: str, **options: Any) -> sa.Column[Any]:
    kind = sa.Text() if target == "jobs.id" else sa.Integer()
    options = {"nullable": False, **options}
    return sa.Column(name, kind, sa.ForeignKey(target, ondelete="CASCADE"), **options)


def _text(name: str, default: str | None = None, *, null: bool = False) -> sa.Column[str]:
    return sa.Column(name, sa.Text(), nullable=null, server_default=default)


def _count(name: str, default: str = "0") -> sa.Column[int]:
    return sa.Column(name, sa.Integer(), nullable=False, server_default=default)


def _flag(name: str, default: str) -> sa.Column[bool]:
    return sa.Column(name, sa.Boolean(), nullable=False, server_default=default)


def _json(name: str) -> sa.Column[Any]:
    return sa.Column(name, pg.JSONB(), nullable=False, server_default="{}")


def _texts(name: str) -> sa.Column[Any]:
    return sa.Column(name, pg.ARRAY(sa.Text()), nullable=False, server_default="{}")


def _time(name: str, *, null: bool = False, now: bool = False) -> sa.Column[Any]:
    return sa.Column(name, TS, nullable=null, server_default=sa.func.now() if now else None)


def _check(column: str, *values: str, name: str | None = None) -> sa.CheckConstraint:
    allowed = ", ".join(f"'{v}'" for v in values)
    return sa.CheckConstraint(f"{column} IN ({allowed})", name=name or f"ck_{column}")


def _salary() -> list[sa.Column[Any]]:
    return [
        sa.Column("salary_min", sa.Numeric(14, 2)),
        sa.Column("salary_max", sa.Numeric(14, 2)),
        sa.Column("salary_currency", sa.Text()),
        sa.Column("salary_period", sa.Text()),
    ]


def _site_tables() -> None:
    _table(
        "sites",
        _id(),
        sa.Column("slug", sa.Text(), nullable=False, unique=True),
        _text("name"),
        _text("url"),
        _text("status", "pending"),
        _text("browser_mode", "headless"),
        _count("scrape_interval_hours", "24"),
        sa.Column("last_good_count", sa.Integer()),
        _count("unreachable_streak"),
        _time("next_run_at", null=True),
        _time("last_run_at", null=True),
        _time("created_at", now=True),
        _time("updated_at", now=True),
        _check("status", "pending", "active", "needs_review", "disabled"),
        _check("browser_mode", "headless", "headed"),
    )
    _table(
        "scraper_versions",
        _id(),
        _ref("site_id", "sites.id"),
        sa.Column("version", sa.Integer(), nullable=False),
        _text("status"),
        _text("strategy"),
        _text("origin", "llm"),
        _texts("allowed_domains"),
        _text("file_path", null=True),
        _text("file_hash", null=True),
        _text("source", null=True),
        _json("validation_report"),
        _time("created_at", now=True),
        sa.UniqueConstraint("site_id", "version"),
        _check("status", "candidate", "accepted", "retired", "rejected"),
    )
    _index("ix_scraper_versions_site_id", "scraper_versions", ["site_id"])
    _table(
        "scrape_runs",
        _id(),
        _ref("site_id", "sites.id"),
        sa.Column(
            "scraper_version_id",
            sa.Integer(),
            sa.ForeignKey("scraper_versions.id", ondelete="SET NULL"),
        ),
        _text("trigger", "manual"),
        _text("method", null=True),
        _text("status", "running"),
        _text("reason_code", null=True),
        _text("error", null=True),
        _count("attempts", "1"),
        _count("records_total"),
        _count("records_valid"),
        _count("records_invalid"),
        _count("added"),
        _count("updated"),
        _count("removed"),
        _count("reactivated"),
        sa.Column("duration_ms", sa.Integer()),
        _time("started_at"),
        _time("finished_at", null=True),
        _check("status", "running", "succeeded", "failed", "voided"),
    )
    _index("ix_scrape_runs_site", "scrape_runs", ["site_id", "started_at"])
    _index("ix_scrape_runs_started", "scrape_runs", ["started_at"])
    _table(
        "review_items",
        _id(),
        _ref("site_id", "sites.id"),
        _text("status", "open"),
        _text("reason_code"),
        _text("detail", null=True),
        _count("occurrences", "1"),
        _time("opened_at"),
        _time("updated_at"),
        _time("resolved_at", null=True),
        _text("resolved_by", null=True),
        _text("resolution_note", null=True),
        _check("status", "open", "resolved"),
    )
    _index(
        "uq_review_open_site",
        "review_items",
        ["site_id"],
        unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )


def _account_tables() -> None:
    _table(
        "users",
        _id(),
        _text("email"),
        _text("password_hash"),
        _json("profile"),
        _time("created_at"),
        _flag("is_admin", "false"),
    )
    _index("uq_users_email_lower", "users", [sa.text("lower(email)")], unique=True)
    _table(
        "sessions",
        sa.Column("token_hash", sa.Text(), primary_key=True),
        _ref("user_id", "users.id"),
        _time("created_at"),
        _time("expires_at"),
    )
    _index("ix_sessions_user", "sessions", ["user_id"])
    _table(
        "saved_searches",
        _id(),
        _ref("user_id", "users.id"),
        _json("filters"),
        _texts("title_words"),
        _flag("active", "true"),
        _flag("email_enabled", "true"),
        _flag("inapp_enabled", "false"),
        _time("created_at"),
    )
    _index("ix_saved_searches_user", "saved_searches", ["user_id"])
    _table(
        "digest_log",
        _id(),
        _ref("user_id", "users.id"),
        _text("status"),
        _time("window_start"),
        _time("window_end"),
        _count("record_count"),
        _texts("record_ids"),
        _text("error", null=True),
        _time("created_at"),
        _check("status", "sending", "sent", "failed", "empty", "dry_run"),
    )
    _index("ix_digest_log_user", "digest_log", ["user_id", "created_at"])


def _job_tables() -> None:
    methods = ("api", "html", "browser", "script")
    _table(
        "job_sites",
        _ref("site_id", "sites.id", primary_key=True, autoincrement=False),
        _text("platform", null=True),
        _json("config"),
        _text("method", null=True),
        _text("note", null=True),
        _count("fail_streak"),
        _text("claude_state", null=True),
        sa.Column("claude_issue", sa.Integer),
        _check("method", *methods, name="ck_job_sites_method"),
        _check("claude_state", "approved", "done", name="ck_job_sites_claude_state"),
    )
    _table(
        "job_texts",
        sa.Column("hash", sa.Text(), primary_key=True),
        _text("body"),
        _text("state", "pending"),
        sa.Column("attempts", sa.SmallInteger(), nullable=False, server_default="0"),
        _time("created_at", now=True),
        _time("formatted_at", null=True),
        _text("company", null=True),
        _text("summary", null=True),
        _texts("skills"),
        _text("category", null=True),
        _text("education", null=True),
        _text("job_type", null=True),
        _text("work_mode", null=True),
        sa.Column("experience_min", sa.Numeric(4, 1)),
        sa.Column("experience_max", sa.Numeric(4, 1)),
        *_salary(),
        _text("quality", null=True),
        _check("state", "pending", "done", "failed", name="ck_job_texts_state"),
        _check("quality", "good", "thin", "spam", name="ck_job_texts_quality"),
    )
    # lz4 reads several times faster than the default compression, for about the same size.
    # Some builds of Postgres come without it (the tests' own does).
    lz4 = sa.text(
        "SELECT 'lz4' = ANY(enumvals) FROM pg_settings WHERE name = 'default_toast_compression'"
    )
    if op.get_bind().scalar(lz4):
        op.execute("ALTER TABLE job_texts ALTER COLUMN body SET COMPRESSION lz4")
    for name, column, where in (
        ("ix_job_texts_pending", "created_at", "state = 'pending'"),
        ("ix_job_texts_formatted", "formatted_at", "formatted_at IS NOT NULL"),
    ):
        _index(name, "job_texts", [column], postgresql_where=sa.text(where))


def _create_jobs() -> None:
    _table(
        "jobs",
        sa.Column("id", sa.Text(), primary_key=True),
        _ref("site_id", "sites.id"),
        _text("ats_id", null=True),
        sa.Column("text_hash", sa.Text(), sa.ForeignKey("job_texts.hash")),
        sa.Column("no_text", sa.Boolean()),
        _text("title"),
        _text("company"),
        _text("url"),
        _text("location", null=True),
        _flag("remote", "false"),
        _text("job_type", null=True),
        _text("experience_level", null=True),
        *_salary(),
        _time("posted_at", null=True),
        _json("extra"),
        sa.Column("embedding", Vector(768)),
        _text("embed_hash", null=True),
        _text("embedded_with", null=True),
        _text("content_hash"),
        _flag("is_active", "true"),
        sa.Column("miss_count", sa.SmallInteger(), nullable=False, server_default="0"),
        _time("first_seen_at"),
        _time("last_seen_at"),
        _time("removed_at", null=True),
        _time("updated_at"),
    )
    _index("ix_jobs_site", "jobs", ["site_id"])
    _index("ix_jobs_text", "jobs", ["text_hash"])
    _index("ix_jobs_updated", "jobs", ["updated_at"])


def _create_job_changes() -> None:
    _table(
        "job_changes",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        _ref("site_id", "sites.id"),
        sa.Column(
            "scrape_run_id", sa.Integer(), sa.ForeignKey("scrape_runs.id", ondelete="SET NULL")
        ),
        _text("kind"),
        _flag("reactivated", "false"),
        _json("diff"),
        _time("created_at"),
        _ref("record_id", "jobs.id"),
        _check("kind", "added", "updated", "removed"),
    )
    _index("ix_job_changes_record", "job_changes", ["record_id"])
    _index("ix_job_changes_created", "job_changes", ["created_at"])


def upgrade() -> None:
    _site_tables()
    _account_tables()
    _job_tables()
    _create_jobs()
    _create_job_changes()
    for table in TABLES:
        # No policies: Supabase's public REST key reads nothing, and the owner is unaffected.
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Nothing: the tables hold rows, and upgrading again finds them as they are."""
