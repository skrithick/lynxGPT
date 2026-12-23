"""The table of crawls: the attempts to write a site's script."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

import lynxlib.registry.models
import lynxlib.scripts.models  # noqa: F401  (the tables that the foreign keys point at)
from lynxlib.db import Base

_TS = DateTime(timezone=True)


class CrawlRun(Base):
    __tablename__ = "crawl_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'needs_review')", name="ck_status"
        ),
        Index("ix_crawl_runs_site", "site_id", "started_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(Text, server_default="running")
    reason_code: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    browser_mode: Mapped[str | None] = mapped_column(Text)
    steps: Mapped[int] = mapped_column(Integer, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    input_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    findings: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    scraper_version_id: Mapped[int | None] = mapped_column(
        ForeignKey("scraper_versions.id", ondelete="SET NULL")
    )
    started_at: Mapped[datetime] = mapped_column(_TS)
    finished_at: Mapped[datetime | None] = mapped_column(_TS)
