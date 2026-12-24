"""Check a raw record and turn it into the row that is stored, or say why it is left out."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from lynxlib.documents import (
    clean_text,
    detect_remote,
    digest,
    parse_country,
    parse_posted,
    parse_salary,
    soften_capitals,
    strip_contacts,
    to_blocks,
)
from lynxlib.documents.text import storable
from lynxlib.fetch import canonical_url
from lynxlib.records.record import InvalidRecord

TITLE_CHARS = (2, 300)
MAX_FIELD_CHARS = 500
MAX_BODY_CHARS = 20_000
_LOCATION_LABEL = re.compile(r"^locations?\b\s*:?\s*", re.I)  # "Locations:Bangalore"
# Clickbait wording: mass-posting accounts use it in 25-78% of their titles, employers under 3%.
_CLICKBAIT = re.compile(
    r"walk.?in|fixed salary|\bhuge\b|\burgent(?:ly)?\b|apply now|freshers? can|\btelecaller\b"
    r"|work from home jobs?|\bearn\b|^hiring\b|is hiring|\bmnc\b",
    re.I,
)
# A posting for no real job: a test entry, or a pool that collects CVs.
_NOT_A_JOB = re.compile(
    r"\b(?:test (?:job|posting|requisition)|do not apply|dummy|talent (?:pool|community|network)"
    r"|general application|open application|future opportunit\w+|expression of interest)\b",
    re.I,
)

# Names and abbreviations that a title in capitals must not lose.
_AS_WRITTEN = [
    "ABAP",
    "ACCA",
    "BFSI",
    "CICS",
    "COBOL",
    "DevOps",
    "DevSecOps",
    "GenAI",
    "GxP",
    "HANA",
    "HTML",
    "ISMS",
    "ITIL",
    "ITSM",
    "JAMF",
    "JIRA",
    "LIMS",
    "MLOps",
    "MSSQL",
    "MySQL",
    "NOSQL",
    "PySpark",
    "QHSE",
    "SCADA",
    "SDET",
    "SIAM",
    "SIEM",
    "SOAR",
    "VLSI",
    "VMware",
]


@dataclass(frozen=True, slots=True)
class CleanJob:
    id: str
    ats_id: str | None
    title: str
    company: str
    url: str
    location: str | None
    remote: bool
    job_type: str | None
    experience_level: str | None
    salary_min: Decimal | None
    salary_max: Decimal | None
    salary_currency: str | None
    salary_period: str | None
    posted_at: datetime | None
    content_hash: str  # of everything above but the id and the posting date
    text_hash: str | None
    body: str | None  # None: the board sent no text, so any stored one stays
    no_text: bool = False  # its page was read and is empty


def is_clickbait(title: str) -> bool:
    return bool(_CLICKBAIT.search(title))


# Personal emails and phone numbers go; role mailboxes such as jobs@ stay.
_scrub = partial(
    strip_contacts,
    keep=re.compile(r"(?:jobs?|careers?|hr|recruit\w*|talent|hiring|info)@", re.I),
)


def body_of(description: object) -> str | None:
    """A job's text as it is stored: clean lines (see `to_blocks`), None when it has none.

    Stored texts are found by a hash of exactly this, and every new hash costs a model call.
    """
    return to_blocks(description, scrub=_scrub, max_chars=MAX_BODY_CHARS)


def _field(raw: Mapping[str, Any], key: str) -> str | None:
    text = clean_text(raw.get(key))
    return storable(text)[:MAX_FIELD_CHARS].strip() or None if text else None


def clean_record(
    raw: Mapping[str, Any], *, board_key: str, company: str, now: datetime, max_age_days: int
) -> CleanJob:
    """The stored form of a raw record. `board_key` names the board its `ats_id` belongs to.

    Raises `InvalidRecord`: "no_title", "title_length", "bad_url", "not_a_job", "not_india",
    "unknown_place" or "stale".
    """
    title = storable(clean_text(raw.get("title")) or "").strip()
    if not title:
        raise InvalidRecord("no_title")
    if not TITLE_CHARS[0] <= len(title) <= TITLE_CHARS[1]:
        raise InvalidRecord("title_length")
    if _NOT_A_JOB.search(title):
        raise InvalidRecord("not_a_job")
    url = str(raw.get("url") or "").strip()
    try:
        parts = urlsplit(url)
        url = canonical_url(url) if parts.scheme in ("http", "https") and parts.hostname else ""
    except ValueError:
        url = ""
    if not url:
        raise InvalidRecord("bad_url")
    location = _LOCATION_LABEL.sub("", _field(raw, "location") or "").strip() or None
    country = parse_country(location, prefer="IN")
    # No location says nothing against India, and the sources already ask for it. An unreadable
    # one ("2 Locations") could be anywhere, and a wrong guess would stay as clutter.
    if country not in (None, "IN"):
        raise InvalidRecord("not_india")
    if country is None and location:
        raise InvalidRecord("unknown_place")
    posted_at = parse_posted(clean_text(raw.get("posted_date")), now)
    if posted_at is not None and now - posted_at > timedelta(days=max_age_days):
        raise InvalidRecord("stale")
    salary = parse_salary(_field(raw, "salary_text"), indian=True)
    ats_id = _field(raw, "ats_id")
    body = body_of(raw.get("description"))
    kept: dict[str, Any] = {
        "ats_id": ats_id,
        "title": soften_capitals(_scrub(title).strip() or title, _AS_WRITTEN),
        "company": _field(raw, "company") or company,
        "url": url,
        "location": location,
        "job_type": _field(raw, "job_type"),
        "experience_level": _field(raw, "experience_level"),
        "remote": detect_remote(location, title, _field(raw, "job_type")),
        "salary_min": salary.min if salary else None,
        "salary_max": salary.max if salary else None,
        "salary_currency": salary.currency if salary else None,
        "salary_period": salary.period if salary else None,
    }
    return CleanJob(
        # the board's own id outlives a change of URL
        id=digest(f"{board_key}:{ats_id}" if ats_id else url),
        **kept,
        posted_at=posted_at,
        content_hash=digest(json.dumps(kept, sort_keys=True, default=str)),
        text_hash=digest(body) if body else None,
        no_text=raw.get("description") == "",
        body=body,
    )
