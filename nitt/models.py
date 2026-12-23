"""The app's tables, as the earlier backend made them: databases already hold them, with rows.

Times are naive UTC.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from lynxlib.db import Base


class Notice(Base):
    __tablename__ = "notice"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    canonical_url: Mapped[str] = mapped_column(String, unique=True, index=True)
    title: Mapped[str] = mapped_column(String)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    current_hash: Mapped[str] = mapped_column(String)
    version_count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime)
    last_checked_at: Mapped[datetime] = mapped_column(DateTime)


class NoticeVersion(Base):
    __tablename__ = "noticeversion"
    __table_args__ = (UniqueConstraint("notice_id", "version_no", name="uq_notice_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    notice_id: Mapped[int] = mapped_column(ForeignKey("notice.id"), index=True)
    version_no: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String)
    raw_snapshot_key: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class SitePage(Base):
    __tablename__ = "sitepage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String, unique=True, index=True)
    title: Mapped[str | None] = mapped_column(String)
    content_type: Mapped[str] = mapped_column(String)
    snapshot_key: Mapped[str] = mapped_column(String)
    content_hash: Mapped[str] = mapped_column(String, default="")
    last_scraped_at: Mapped[datetime] = mapped_column(DateTime)
