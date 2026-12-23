"""The table of review items."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from lynxlib.db import Base
from lynxlib.registry.models import Site

_TS = DateTime(timezone=True)


class ReviewItem(Base):
    __tablename__ = "review_items"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'resolved')", name="ck_status"),
        Index(
            "uq_review_open_site", "site_id", unique=True, postgresql_where=text("status = 'open'")
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey(Site.id, ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(Text, server_default="open")
    reason_code: Mapped[str] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)
    occurrences: Mapped[int] = mapped_column(Integer, server_default="1")
    opened_at: Mapped[datetime] = mapped_column(_TS)
    updated_at: Mapped[datetime] = mapped_column(_TS)
    resolved_at: Mapped[datetime | None] = mapped_column(_TS)
    resolved_by: Mapped[str | None] = mapped_column(Text)
    resolution_note: Mapped[str | None] = mapped_column(Text)
