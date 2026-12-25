"""The jobs tables. Kept small on purpose: the free Supabase plan holds 500 MB.

The sites themselves, their scraper scripts, runs and review items are in the library's tables.
A description is stored once in `job_texts`, however many jobs share it, and its raw text is
replaced by the formatted one. Search indexes live in the local index, not here.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from jobs.facts import DEGREES, SHIFTS
from lynxlib.db import Base
from lynxlib.records.mixins import ChangeMixin, RecordMixin
from lynxlib.records.record import RecordType, RecordTypeError

TS = DateTime(timezone=True)
METHODS = ("api", "html", "browser", "script")
TEXT_STATES = ("pending", "done", "failed")
QUALITIES = ("good", "thin", "spam")
# A site sent to Claude by an admin, and one that runs on Claude's script. Those that wait for an
# admin's decision have an open review item instead: see `claude_queue`.
CLAUDE_STATES = ("approved", "done")


def _check(table: str, col: str, values: tuple[str, ...]) -> CheckConstraint:
    allowed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{col} IN ({allowed})", name=f"ck_{table}_{col}")


class JobSite(Base):
    """What this app keeps about one of its sites, and how it was last read successfully."""

    __tablename__ = "job_sites"
    __table_args__ = (
        _check("job_sites", "method", METHODS),
        _check("job_sites", "claude_state", CLAUDE_STATES),
    )

    site_id: Mapped[int] = mapped_column(
        ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    platform: Mapped[str | None] = mapped_column(Text)  # an adapter's name; null: any other site
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    method: Mapped[str | None] = mapped_column(Text)  # what worked last time; null: not yet run
    note: Mapped[str | None] = mapped_column(Text)  # why it last failed, or is disabled
    fail_streak: Mapped[int] = mapped_column(Integer, server_default="0")
    claude_state: Mapped[str | None] = mapped_column(Text)
    claude_issue: Mapped[int | None] = mapped_column(Integer)  # on GitHub, while Claude is asked


class JobText(Base):
    """A distinct job description, keyed by the hash of its raw text, and what the LLM read."""

    __tablename__ = "job_texts"
    __table_args__ = (
        _check("job_texts", "state", TEXT_STATES),
        _check("job_texts", "quality", QUALITIES),
        _check("job_texts", "degree", DEGREES),
        _check("job_texts", "shift", SHIFTS),
        Index("ix_job_texts_pending", "created_at", postgresql_where=text("state = 'pending'")),
        Index(
            "ix_job_texts_formatted",
            "formatted_at",
            postgresql_where=text("formatted_at IS NOT NULL"),
        ),
    )

    hash: Mapped[str] = mapped_column(Text, primary_key=True)
    body: Mapped[str] = mapped_column(Text)  # raw while pending, then "" or Markdown
    state: Mapped[str] = mapped_column(Text, server_default="pending")
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    created_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    formatted_at: Mapped[datetime | None] = mapped_column(TS)
    company: Mapped[str | None] = mapped_column(Text)  # the employer, as the text names it
    summary: Mapped[str | None] = mapped_column(Text)
    skills: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    category: Mapped[str | None] = mapped_column(Text)
    education: Mapped[str | None] = mapped_column(Text)
    job_type: Mapped[str | None] = mapped_column(Text)
    work_mode: Mapped[str | None] = mapped_column(Text)
    experience_min: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    experience_max: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    salary_min: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    salary_max: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    salary_currency: Mapped[str | None] = mapped_column(Text)
    salary_period: Mapped[str | None] = mapped_column(Text)
    quality: Mapped[str | None] = mapped_column(Text)
    # Null: the text does not say. See `facts`.
    degree: Mapped[str | None] = mapped_column(Text)  # the lowest that is enough
    branches: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    benefits: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    shift: Mapped[str | None] = mapped_column(Text)
    travel: Mapped[bool | None] = mapped_column(Boolean)
    relocation: Mapped[bool | None] = mapped_column(Boolean)  # whether the employer helps
    cgpa_min: Mapped[Decimal | None] = mapped_column(Numeric(4, 2))  # out of ten
    marks_min: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))  # per cent
    grad_years: Mapped[list[int] | None] = mapped_column(ARRAY(SmallInteger))
    walk_in: Mapped[bool | None] = mapped_column(Boolean)
    women: Mapped[bool | None] = mapped_column(Boolean)  # only for women, or prefers them
    closes_on: Mapped[date | None] = mapped_column(Date)
    industry: Mapped[str | None] = mapped_column(Text)  # the employer's
    # the short version of the text, which is dropped when it has one: see `formatter.kept_text`
    key_duties: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    key_needs: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    title: Mapped[str | None] = mapped_column(Text)  # of the job it was read with, made clean
    level: Mapped[str | None] = mapped_column(Text)  # by that title: one of `titles.LEVELS`
    fresher: Mapped[bool | None] = mapped_column(Boolean)  # open to people without experience


class JobLabel(Base):
    """What the model made of a short text of jobs: see `labels`. "{}": nothing."""

    __tablename__ = "job_labels"
    __table_args__ = (Index("ix_job_labels_created", "created_at"),)

    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    raw: Mapped[str] = mapped_column(Text, primary_key=True)
    answer: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(TS)


class Job(RecordMixin, Base):
    """One posting as its site lists it. An unchanged job is never written again.

    `updated_at` moves whenever the search index must read the job again.
    """

    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_site", "site_id"),
        Index("ix_jobs_text", "text_hash"),
        Index("ix_jobs_updated", "updated_at"),
    )

    ats_id: Mapped[str | None] = mapped_column(Text)
    text_hash: Mapped[str | None] = mapped_column(ForeignKey("job_texts.hash"))
    # Whether its page was read and is empty; null: not known.
    no_text: Mapped[bool | None] = mapped_column(Boolean)
    title: Mapped[str] = mapped_column(Text)
    company: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(Text)
    remote: Mapped[bool] = mapped_column(Boolean, server_default="false")
    job_type: Mapped[str | None] = mapped_column(Text)
    experience_level: Mapped[str | None] = mapped_column(Text)
    salary_min: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))  # from the site itself
    salary_max: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    salary_currency: Mapped[str | None] = mapped_column(Text)
    salary_period: Mapped[str | None] = mapped_column(Text)
    # when it was posted, in the site's own words of the day it was first seen: see `labels`
    posted_text: Mapped[str | None] = mapped_column(Text)
    miss_count: Mapped[int] = mapped_column(SmallInteger, server_default="0")


class JobChange(ChangeMixin, Base):
    __tablename__ = "job_changes"
    __record_table__ = "jobs"
    __table_args__ = (
        Index("ix_job_changes_record", "record_id"),
        Index("ix_job_changes_created", "created_at"),
    )


def _normalize(_raw: Mapping[str, Any], _site: Mapping[str, str], _now: datetime) -> dict[str, Any]:
    raise RecordTypeError(
        "a job's text goes to a table of its own: clean it with `normalize.clean_record` and save "
        "it with `store.save_results`"
    )


JOBS = RecordType(
    model=Job,
    change_model=JobChange,
    content_fields=(
        "ats_id", "title", "company", "url", "location", "remote", "job_type", "experience_level",
        "salary_min", "salary_max", "salary_currency", "salary_period", "text_hash",
    ),
    fill_once=("posted_text",),
    normalize=_normalize,
    embed_text=lambda job: str(job["title"]),  # jobs are not embedded
    keep_known=("text_hash", "no_text"),
    opaque={"text_hash": "description"},
)  # fmt: skip
