"""The tables of saved searches, of what was mailed, and of what was read in the inbox."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from lynxlib.accounts.models import User
from lynxlib.db import Base

_TS = DateTime(timezone=True)


class SavedSearch(Base):
    __tablename__ = "saved_searches"
    __table_args__ = (Index("ix_saved_searches_user", "user_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(User.id, ondelete="CASCADE"))
    filters: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    title_words: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    active: Mapped[bool] = mapped_column(Boolean, server_default="true")
    email_enabled: Mapped[bool] = mapped_column(Boolean, server_default="true")
    inapp_enabled: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = mapped_column(_TS)


class DigestLog(Base):
    """One run for one person. `sending` marks a mail on its way, `window_end` how far the
    matching went."""

    __tablename__ = "digest_log"
    __table_args__ = (
        CheckConstraint(
            "status IN ('sending', 'sent', 'failed', 'empty', 'dry_run')", name="ck_status"
        ),
        Index("ix_digest_log_user", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(User.id, ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(Text)
    window_start: Mapped[datetime] = mapped_column(_TS)
    window_end: Mapped[datetime] = mapped_column(_TS)
    record_count: Mapped[int] = mapped_column(Integer, server_default="0")
    record_ids: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(_TS)


class InboxMark(Base):
    """What a person has read of one source of their inbox: all up to `read_to`, and `read_ids`."""

    __tablename__ = "inbox_marks"

    user_id: Mapped[int] = mapped_column(ForeignKey(User.id, ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(Text, primary_key=True)
    read_to: Mapped[datetime | None] = mapped_column(_TS)
    read_ids: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
