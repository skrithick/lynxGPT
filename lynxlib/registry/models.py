"""The table of sites."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from lynxlib.db import Base

_TS = DateTime(timezone=True)


class Site(Base):
    __tablename__ = "sites"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'active', 'needs_review', 'disabled')", name="ck_status"
        ),
        CheckConstraint("browser_mode IN ('headless', 'headed')", name="ck_browser_mode"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    browser_mode: Mapped[str] = mapped_column(Text, server_default="headless")
    scrape_interval_hours: Mapped[int] = mapped_column(Integer, server_default="24")
    last_good_count: Mapped[int | None] = mapped_column(Integer)
    unreachable_streak: Mapped[int] = mapped_column(Integer, server_default="0")
    next_run_at: Mapped[datetime | None] = mapped_column(_TS)
    last_run_at: Mapped[datetime | None] = mapped_column(_TS)
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(_TS, server_default=func.now())
