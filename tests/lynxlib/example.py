"""A neutral record type, a "listing", for the tests of the blocks that work on records."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import DDL, Boolean, Computed, DateTime, Index, Numeric, Text, event, select
from sqlalchemy.dialects.postgresql import ARRAY, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from lynxlib.db import Base
from lynxlib.documents.parsers import clean_list, clean_text, parse_posted, parse_salary
from lynxlib.records.mixins import ChangeMixin, RecordMixin
from lynxlib.records.record import InvalidRecord, RecordType, content_hash, record_id
from lynxlib.registry.models import Site
from lynxlib.search.filters import (
    FilterDef,
    FilterSet,
    at_least,
    contains,
    equals,
    has_all,
    letters_contains,
    since,
)
from lynxlib.search.queries import SearchType

_FIELDS = ("title", "url", "company", "location", "salary_text", "posted_date",
           "description", "skills", "extra")  # fmt: skip

# What the text search looks at, weighted. A generated column may only call an IMMUTABLE function.
_TSV_FUNCTION = """
CREATE OR REPLACE FUNCTION listing_tsv(
    title text, company text, location text, skills text[], description text
) RETURNS tsvector LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT setweight(to_tsvector('english', coalesce(title, '')), 'A')
        || setweight(to_tsvector('english', coalesce(company, '')), 'B')
        || setweight(to_tsvector('english', coalesce(array_to_string(skills, ' '), '')), 'B')
        || setweight(to_tsvector('english', coalesce(location, '')), 'C')
        || setweight(to_tsvector('english', left(coalesce(description, ''), 20000)), 'D')
$$
"""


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
    # Filled by the tests of search; `normalize` leaves them empty.
    job_type: Mapped[str | None] = mapped_column(Text)
    remote: Mapped[bool] = mapped_column(Boolean, server_default="false")
    country: Mapped[str | None] = mapped_column(Text)
    search_vector: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed("listing_tsv(title, company, location, skills, description)", persisted=True),
    )


event.listen(Listing.__table__, "before_create", DDL(_TSV_FUNCTION))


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


def _site_id(slug: str) -> Any:
    return select(Site.id).where(Site.slug == slug).scalar_subquery()


FILTERS = FilterSet(
    (
        FilterDef("company", "str", "Company name contains this text", contains(Listing.company)),
        FilterDef("location", "str", "Location contains this text", contains(Listing.location)),
        FilterDef("job_type", "str", "Employment type", letters_contains(Listing.job_type)),
        FilterDef("skills_all", "str_list", "Must list all of these", has_all(Listing.skills)),
        FilterDef("remote", "bool", "Only remote or only on-site", equals(Listing.remote)),
        FilterDef("country", "str", "Two-letter country code", equals(Listing.country, str.upper)),
        FilterDef(
            "min_salary",
            "int",
            "The top salary is at least this",
            at_least(Listing.salary_max, Listing.salary_min),
        ),
        FilterDef(
            "posted_after",
            "date",
            "Posted on or after this ISO date (YYYY-MM-DD)",
            since(Listing.posted_at, Listing.first_seen_at),
        ),
        FilterDef("site", "str", "Site slug", equals(Listing.site_id, _site_id)),
    )
)

SEARCH = SearchType(
    kind=LISTINGS,
    filters=FILTERS,
    summary=("company", "location", "url", "salary_text", "posted_at", "remote"),
    newest=("posted_at", "first_seen_at"),
    title="title",
    vector="search_vector",
    fuzzy=("company",),
    synonyms=(("intern", "interns", "internship", "internships"),),
    body="description",
    detail=("skills",),
)
