"""Record checks, and the stored form of a record."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from jobs.normalize import CleanJob, body_of, clean_record, is_clickbait, posted_words
from lynxlib.records.record import InvalidRecord

NOW = datetime(2026, 12, 23, tzinfo=UTC)


def clean(**raw: Any) -> CleanJob:
    record = {"title": "Software Engineer", "url": "https://acme.com/jobs/1", "ats_id": "1", **raw}
    return clean_record(record, board_key="acme", company="Acme", now=NOW, max_age_days=365)


def test_personal_contacts_go_and_role_mailboxes_stay() -> None:
    text = body_of("<p>Mail ravi.k@acme.com or jobs@acme.com</p><p>Call +91 98765 43210</p>")
    assert text == "Mail  or jobs@acme.com\nCall"
    assert clean(title="Cook 98765 43210").title == "Cook"


def test_stored_texts_and_ids_keep_their_hashes() -> None:
    # Another value would store every job anew and send every text to the model again.
    job = clean(description="<h2>Role</h2><p>Build <b>things</b></p><ul><li>Java</li></ul>")
    assert job.body == "## Role\nBuild things\n- Java"
    assert (job.id, job.text_hash, job.content_hash) == (
        "1dd5b5abb774369a886c0c32b5483f55",
        "e2aa0b78e993a660579e823ca2a8822a",
        "fa0c9181c3997093c98de9bca02fe077",
    )


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ({"title": None}, "no_title"),
        ({"title": "x" * 400}, "title_length"),
        ({"title": "Join our Talent Community"}, "not_a_job"),
        ({"url": "javascript:void(0)"}, "bad_url"),
        ({"url": "https://[broken"}, "bad_url"),
        ({"location": "Berlin, Germany"}, "not_india"),
        ({"location": "2 Locations"}, "unknown_place"),
        ({"posted_date": "2024-01-01"}, "stale"),
    ],
)
def test_rejected_records(raw: dict[str, Any], reason: str) -> None:
    with pytest.raises(InvalidRecord) as failed:
        clean(**raw)
    assert failed.value.reason == reason


def test_a_job_in_several_places_counts_as_indian() -> None:
    assert clean(location="London, UK; Pune, India").location == "London, UK; Pune, India"


def test_identity_survives_a_new_url_and_hashes_see_real_changes_only() -> None:
    old = clean(description="<p>Text</p>", posted_date="2026-12-01")
    moved = clean(url="https://acme.com/en/jobs/1", description="<div>Text</div>")
    assert moved.id == old.id
    assert moved.text_hash == old.text_hash  # only the markup changed
    assert moved.content_hash != old.content_hash
    later = clean(posted_date=str((NOW - timedelta(days=1)).date()))
    assert later.content_hash == old.content_hash


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("Posted  30+ Days Ago", "Posted 30+ Days Ago"),
        ("2026-12-01T10:15:30.123Z", "2026-12-01"),
        ("2026-12-01 10:15", "2026-12-01"),
        (1796083200000, "2026-12-01"),
        ("1796083200", "2026-12-01"),
        ("07/12/2026", "07/12/2026"),
        ("", None),
        (None, None),
    ],
)
def test_a_posting_date_stays_in_the_sites_words(given: object, kept: str | None) -> None:
    assert posted_words(given) == kept


def test_what_postgres_cannot_store_is_removed() -> None:
    job = clean(title="Engineer\0 \ud800", location="Pune\0", description="a\0b")
    assert "\0" not in f"{job.title}{job.location}{job.body}"
    job.title.encode()


def test_salary_reaches_the_row() -> None:
    assert clean(salary_text="6 LPA").salary_min == Decimal(600_000)


def test_clickbait() -> None:
    assert is_clickbait("Urgent Hiring Freshers Can Apply")
    assert not is_clickbait("Night Shift Voice Process Associate")
