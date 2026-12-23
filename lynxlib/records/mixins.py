"""The columns that an app's record table and its change table take from the library.

The app adds its own columns and indexes. `sync` looks rows up by `site_id` and `is_active`, so
index those.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar

from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

import lynxlib.registry.models
import lynxlib.scripts.models  # noqa: F401  (the tables that the foreign keys point at)
from lynxlib.retrieval.models import EMBED_DIM

_TS = DateTime(timezone=True)


class RecordMixin:
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    extra: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBED_DIM))
    embed_hash: Mapped[str | None] = mapped_column(Text)  # of the text that was embedded
    embedded_with: Mapped[str | None] = mapped_column(Text)  # `LLMClient.embed_id`
    content_hash: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default="true")
    miss_count: Mapped[int] = mapped_column(Integer, server_default="0")
    first_seen_at: Mapped[datetime] = mapped_column(_TS)
    last_seen_at: Mapped[datetime] = mapped_column(_TS)
    removed_at: Mapped[datetime | None] = mapped_column(_TS)
    updated_at: Mapped[datetime] = mapped_column(_TS)


class ChangeMixin:
    """One entry of the change log; `__record_table__` names the table that `record_id` is in."""

    __record_table__: ClassVar[str]

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    scrape_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("scrape_runs.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(
        Text, CheckConstraint("kind IN ('added', 'updated', 'removed')", name="ck_kind")
    )
    reactivated: Mapped[bool] = mapped_column(Boolean, server_default="false")
    diff: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(_TS)

    @declared_attr
    def record_id(cls) -> Mapped[str]:
        return mapped_column(ForeignKey(f"{cls.__record_table__}.id", ondelete="CASCADE"))
