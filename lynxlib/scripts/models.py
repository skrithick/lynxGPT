"""The tables of scraper versions and of their runs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

import lynxlib.registry.models  # noqa: F401  (the table that `site_id` points at)
from lynxlib.db import Base

_TS = DateTime(timezone=True)


class ScraperVersion(Base):
    __tablename__ = "scraper_versions"
    __table_args__ = (
        UniqueConstraint("site_id", "version"),
        CheckConstraint(
            "status IN ('candidate', 'accepted', 'retired', 'rejected')", name="ck_status"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    strategy: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(Text, server_default="llm")
    allowed_domains: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    file_path: Mapped[str | None] = mapped_column(Text)
    file_hash: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(Text)
    validation_report: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=func.now())


class ScrapeRun(Base):
    __tablename__ = "scrape_runs"
    __table_args__ = (
        CheckConstraint("status IN ('running', 'succeeded', 'failed', 'voided')", name="ck_status"),
        Index("ix_scrape_runs_site", "site_id", "started_at"),
        Index("ix_scrape_runs_started", "started_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    scraper_version_id: Mapped[int | None] = mapped_column(
        ForeignKey("scraper_versions.id", ondelete="SET NULL")
    )
    trigger: Mapped[str] = mapped_column(Text, server_default="manual")
    # How the records were got, where an app reads sites in other ways than by a script.
    method: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="running")
    reason_code: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, server_default="1")
    records_total: Mapped[int] = mapped_column(Integer, server_default="0")
    records_valid: Mapped[int] = mapped_column(Integer, server_default="0")
    records_invalid: Mapped[int] = mapped_column(Integer, server_default="0")
    added: Mapped[int] = mapped_column(Integer, server_default="0")
    updated: Mapped[int] = mapped_column(Integer, server_default="0")
    removed: Mapped[int] = mapped_column(Integer, server_default="0")
    reactivated: Mapped[int] = mapped_column(Integer, server_default="0")
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(_TS)
    finished_at: Mapped[datetime | None] = mapped_column(_TS)
