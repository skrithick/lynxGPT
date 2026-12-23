"""A neutral record type, a "listing", for the tests of the blocks that work on records."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import DateTime, Index, Numeric, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from lynxlib.db import Base
from lynxlib.documents.parsers import clean_list, clean_text, parse_posted, parse_salary
from lynxlib.records.mixins import ChangeMixin, RecordMixin
from lynxlib.records.record import InvalidRecord, RecordType, content_hash, record_id

_FIELDS = ("title", "url", "company", "location", "salary_text", "posted_date",
           "description", "skills", "extra")  # fmt: skip


class Listing(RecordMixin, Base):
    __tablename__ = "listings"
    __table_args__ = (Index("ix_listings_site_active", "site_id", "is_active"),)

    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    company: Mapped[str] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(Text)
    salary_text: Mapped[str | None] = mapped_column(Text)
    salary_min: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    salary_max: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    posted_date: Mapped[str | None] = mapped_column(Text)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    description: Mapped[str | None] = mapped_column(Text)
    skills: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")


class ListingChange(ChangeMixin, Base):
    __tablename__ = "listing_changes"
    __record_table__ = "listings"


def normalize(raw: Mapping[str, Any], defaults: Mapping[str, str], now: datetime) -> dict[str, Any]:
    title = clean_text(raw.get("title"))
    if title is None:
        raise InvalidRecord("missing_title")
    if not 2 <= len(title) <= 400:
        raise InvalidRecord("title_length")
    url = clean_text(raw.get("url"))
    if url is not None:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            raise InvalidRecord("bad_url")
    company = clean_text(raw.get("company")) or clean_text(defaults["name"]) or ""
    location, salary_text, posted_date, description = (
        clean_text(raw.get(k)) for k in ("location", "salary_text", "posted_date", "description")
    )
    extra = {k: v for k, v in raw.items() if k not in _FIELDS}
    if isinstance(raw.get("extra"), dict):
        extra = {**raw["extra"], **extra}
    skills = clean_list(raw.get("skills"))
    content = {
        "title": title,
        "url": url,
        "company": company,
        "location": location,
        "salary_text": salary_text,
        "posted_date": posted_date,
        "description": description,
        "skills": sorted(s.lower() for s in skills),
        "extra": extra,
    }
    salary = parse_salary(salary_text)
    return {
        **content,
        "id": record_id(url, company, title),
        "skills": skills,
        "salary_min": salary.min if salary else None,
        "salary_max": salary.max if salary else None,
        "posted_at": parse_posted(posted_date, now),
        "content_hash": content_hash(content),
    }


def embed_text(values: Mapping[str, Any]) -> str:
    parts = [
        values.get("title"),
        values.get("company"),
        values.get("location"),
        ", ".join(values.get("skills") or []),
        (values.get("description") or "")[:2000],
    ]
    return "\n".join(p for p in parts if p)


LISTINGS = RecordType(
    model=Listing,
    change_model=ListingChange,
    content_fields=("title", "url", "company", "location", "salary_text", "description", "skills"),
    fill_once=("posted_date", "posted_at"),
    normalize=normalize,
    embed_text=embed_text,
)
