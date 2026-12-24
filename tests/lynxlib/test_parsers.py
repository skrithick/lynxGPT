"""Salary, date, remote and place parsers, and text cleaning."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from lynxlib.documents import (
    Salary,
    clean_list,
    clean_text,
    detect_remote,
    parse_country,
    parse_posted,
    parse_salary,
)

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("$120,000 - $150,000 per year", Salary(D(120000), D(150000), "USD", "year")),
        ("€60k–€75k", Salary(D(60000), D(75000), "EUR", "year")),
        ("£45,000 a year", Salary(D(45000), D(45000), "GBP", "year")),
        ("USD 100000-120000", Salary(D(100000), D(120000), "USD", "year")),
        ("$50/hr", Salary(D(50), D(50), "USD", "hour")),
        ("$5,000 per month", Salary(D(5000), D(5000), "USD", "month")),
        ("80K", Salary(D(80000), D(80000), None, "year")),
        ("Up to $90k", Salary(None, D(90000), "USD", "year")),
        ("From €40,000", Salary(D(40000), None, "EUR", "year")),
        ("60-75k", Salary(D(60000), D(75000), None, "year")),
        ("₹1,200,000 per year", Salary(D(1200000), D(1200000), "INR", "year")),
        ("1.5m", Salary(D(1500000), D(1500000), None, "year")),
        ("¥5000 daily", Salary(D(5000), D(5000), "JPY", "day")),
        ("cad 2000 weekly", Salary(D(2000), D(2000), "CAD", "week")),
        ("150000-100000 pa", Salary(D(100000), D(150000), None, "year")),
        ("1000", Salary(D(1000), D(1000), None, None)),
        ("20 per annum", Salary(D(20), D(20), None, "year")),
    ],
)
def test_parse_salary(text: str, expected: Salary) -> None:
    assert parse_salary(text) == expected


@pytest.mark.parametrize("text", ["Competitive", "", None])
def test_parse_salary_none(text: str | None) -> None:
    assert parse_salary(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-01-02", datetime(2026, 1, 2, tzinfo=UTC)),
        ("2026-01-02T10:00:00Z", datetime(2026, 1, 2, 10, tzinfo=UTC)),
        ("2026-01-02T10:00:00+02:00", datetime(2026, 1, 2, 8, tzinfo=UTC)),
        ("2026-01-02T10:00:00", datetime(2026, 1, 2, 10, tzinfo=UTC)),
        ("Jan 2, 2026", datetime(2026, 1, 2, tzinfo=UTC)),
        ("2 January 2026", datetime(2026, 1, 2, tzinfo=UTC)),
        ("01/02/2026", datetime(2026, 1, 2, tzinfo=UTC)),
        ("1767312000", datetime(2026, 1, 2, tzinfo=UTC)),
        ("1767312000000", datetime(2026, 1, 2, tzinfo=UTC)),
        ("today", NOW),
        ("Just now", NOW),
        ("yesterday", NOW - timedelta(days=1)),
        ("5 minutes ago", NOW - timedelta(minutes=5)),
        ("3 hours ago", NOW - timedelta(hours=3)),
        ("Posted 3 days ago", NOW - timedelta(days=3)),
        ("2 weeks ago", NOW - timedelta(weeks=2)),
        ("2 months ago", NOW - timedelta(days=60)),
        ("30+ days ago", NOW - timedelta(days=30)),
        ("an hour ago", NOW - timedelta(hours=1)),
        ("Posted on Jan 2, 2026", datetime(2026, 1, 2, tzinfo=UTC)),
        ("2026-01-11", datetime(2026, 1, 11, tzinfo=UTC)),
    ],
)
def test_parse_posted(text: str, expected: datetime) -> None:
    assert parse_posted(text, NOW) == expected


@pytest.mark.parametrize("text", [None, "", "  ", "garbage", "2026-01-20", "13/45/2026"])
def test_parse_posted_none(text: str | None) -> None:
    assert parse_posted(text, NOW) is None


@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        (("Remote",), True),
        (("Work from home",), True),
        (("WFH",), True),
        (("Anywhere in the world",), True),
        (("Distributed team",), True),
        (("No remote",), False),
        (("not remote",), False),
        (("Non-remote role",), False),
        (("Onsite", None, "Engineer"), False),
        ((None, "Senior Engineer (Remote)"), True),
        (("Remotely",), False),
        ((), False),
    ],
)
def test_detect_remote(texts: tuple[str | None, ...], expected: bool) -> None:
    assert detect_remote(*texts) is expected


@pytest.mark.parametrize(
    ("loc", "expected"),
    [
        ("USA", "US"),
        ("United States", "US"),
        ("U.S.", "US"),
        ("Remote - US", "US"),
        ("Remote, UK", "GB"),
        ("Remote (DE)", "DE"),
        ("Remote - ZZ", None),
        ("London, England", "GB"),
        ("Deutschland", "DE"),
        ("Canada", "CA"),
        ("Toronto, ON", "CA"),
        ("Berlin, DE", "DE"),
        ("Pune, IN", "IN"),
        ("Indianapolis, IN", "US"),
        ("Vancouver, BC", "CA"),
        ("New York, NY", "US"),
        ("Palo Alto, CA", "US"),
        ("Austin, Texas", "US"),
        ("Texas", "US"),
        ("Remote", None),
        ("", None),
        (None, None),
        ("Nowhere Land", None),
        ("India", "IN"),
        ("Bengaluru", "IN"),
        ("Bangalore, Karnataka", "IN"),
        ("Berlin", "DE"),
        ("Munich, Germany", "DE"),
        ("Paris", "FR"),
        ("Sydney", "AU"),
        ("Tel Aviv", "IL"),
        ("São Paulo", "BR"),
        ("Mexico City", "MX"),
        ("Dubai", "AE"),
        ("Greater London Area", "GB"),
        ("San Francisco Bay Area", "US"),
        ("Singapore", "SG"),
        ("Zurich", "CH"),
        ("Tokyo (Hybrid)", "JP"),
        ("Dublin, Ireland", "IE"),
        ("Hong Kong", "HK"),
        ("New Zealand", "NZ"),
        ("United Arab Emirates", "AE"),
        # the ways Indian places are commonly written
        ("IN, TN, Chennai", "IN"),
        ("IN, UT, Dehradun", "IN"),
        ("IN, TS, Virtual", "IN"),
        ("Hyderabad, TS, IN", "IN"),
        ("Salem, TN, IN", "IN"),
        ("Bengaluru, IND-29, IND, 560035", "IN"),
        ("Hyderabad, Telangāna, India", "IN"),
        ("Mahārāshtra", "IN"),
        ("Chennai, TN", "IN"),
        ("Kolkata(WB)", "IN"),
        ("Navi Mumbai(MA)", "IN"),
        ("HYD/BLR/GGM", "IN"),
        ("['Gurugram', 'Noida']", "IN"),
        ("TRIVANDRUM", "IN"),
        ("Goa", "IN"),
        ("Greater Noida", "IN"),
        # several places, one of them Indian
        ("Santa Clara, California, United States; Bengaluru, India", "IN"),
        ("Singapore; Pune", "IN"),
        # places that only look Indian
        ("Delhi, NY", "US"),
        ("Salem, OR", "US"),
        ("Kochi, Japan", "JP"),
        ("Hyderabad, Sindh, Pakistan", "PK"),
        ("Cebu", "PH"),
        ("Birmingham·United Kingdom", "GB"),
        ("Dallas·United States", "US"),
        ("Nashville, TN", "US"),
        ("2 Locations", None),
        ("Remote - India - Remote; Remote - Remote", "IN"),
        ("Bengaluru - India -   Bengaluru,  560071 India; Remote - Remote", "IN"),
        ("Remote - Americas - Remote; Remote - Remote", "XX"),
        ("Remote - APAC - Remote", None),  # may include India, so it isn't ruled out
    ],
)
def test_parse_country(loc: str | None, expected: str | None) -> None:
    assert parse_country(loc, prefer="IN") == expected


@pytest.mark.parametrize(
    ("loc", "prefer", "expected"),
    [
        ("London; Pune", None, "GB"),
        ("London; Pune", "IN", "IN"),
        ("London; Pune", "US", "GB"),  # a preference that is not among them changes nothing
        ("Pune; London", None, "IN"),
        ("Pune; London", "GB", "GB"),
        ("Nowhere Land | Berlin\nPune", None, "DE"),  # the first place that is recognised
        ("Chennai, TN", None, "IN"),  # reading one place does not depend on the preference
        ("HYD/BLR/GGM", None, "IN"),
        ("Nowhere Land", "IN", None),
    ],
)
def test_parse_country_among_several_places(
    loc: str, prefer: str | None, expected: str | None
) -> None:
    assert parse_country(loc, prefer=prefer) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        (b"x", None),
        (True, None),
        (5, "5"),
        (1.5, "1.5"),
        ("  a&amp;b <b>bold</b>\u00a0text\u200b ", "a&b bold text"),
        ("<br/>", None),
        ('<p class="x">one</p><br />two', "one two"),
    ],
)
def test_clean_text(raw: object, expected: str | None) -> None:
    assert clean_text(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Python, SQL; python|Go\nrust", ["Python", "SQL", "Go", "rust"]),
        (["A", " a ", None, "B", 3], ["A", "B", "3"]),
        (("x",), ["x"]),
        (None, []),
        (5, []),
    ],
)
def test_clean_list(raw: object, expected: list[str]) -> None:
    assert clean_list(raw) == expected


# --- text that cannot be read gives nothing, never an exception ----------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "99999999999 days ago",  # more than a timedelta holds
        "999999 months ago",  # before the first year
        "9" * 5000 + " days ago",  # more digits than int() takes
        "²" * 10,  # digits to str.isdigit, not to int()
        "①" * 13,
        "0001-01-01T00:00:00+05:00",  # before the first year once in UTC
        "9999-12-31T23:00:00-05:00",
    ],
    ids=["delta", "before-year-1", "long", "superscript", "circled", "year-0", "year-10000"],
)
def test_parse_posted_unreadable(text: str) -> None:
    assert parse_posted(text, NOW) is None


@pytest.mark.parametrize(
    "text",
    ["$" + "9" * 1_100_000, "9" * 999_998 + "m", "1-" + "9" * 1_100_000],
    ids=["one", "multiplied", "range"],
)
def test_parse_salary_too_large_a_number(text: str) -> None:
    assert parse_salary(text) is None


@pytest.mark.parametrize(
    "raw",
    ["a &#" + "1" * 5000 + "; b", 10**5000],
    ids=["character-reference", "integer"],
)
def test_clean_text_unreadable(raw: object) -> None:
    assert clean_text(raw) is None
    assert clean_list([raw, "kept"]) == ["kept"]


def test_clean_text_keeps_a_long_run_of_unclosed_brackets() -> None:
    assert clean_text("<" * 100_000) == "<" * 100_000


def test_clean_list_skips_only_the_unreadable_item() -> None:
    assert clean_list("Go, &#" + "1" * 5000 + ", SQL") == ["Go", "SQL"]


@pytest.mark.parametrize(
    "text",
    ["9" * 20_000, "1 day " * 5000, "3 days ago" + " ." * 100],
    ids=["digits", "repeats", "readable-start"],
)
def test_parse_posted_too_long_to_be_a_date(text: str) -> None:
    assert parse_posted(text, NOW) is None


def test_parse_posted_length_is_counted_after_stripping() -> None:
    assert parse_posted(" " * 500 + "3 days ago" + " " * 500, NOW) == NOW - timedelta(days=3)


# --- salaries as Indian texts write them ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("INR 10-12 lakh", Salary(D(1_000_000), D(1_200_000), "INR", "year")),
        ("4.5 LPA to 6 LPA", Salary(D(450_000), D(600_000), "INR", "year")),
        ("₹ 3,00,000 - 4,50,000 P.A.", Salary(D(300_000), D(450_000), "INR", "year")),
        ("Up to 12 LPA", Salary(None, D(1_200_000), "INR", "year")),
        ("from 5 LPA", Salary(D(500_000), None, "INR", "year")),
        ("Rs. 25,000 per month", Salary(D(25_000), D(25_000), "INR", "month")),
        ("Rs 25000 pm", Salary(D(25_000), D(25_000), "INR", "month")),
        ("1.2 Cr", Salary(D(12_000_000), D(12_000_000), "INR", "year")),
        ("USD 100k-120k per year", Salary(D(100_000), D(120_000), "USD", "year")),
    ],
)
def test_parse_salary_indian(text: str, expected: Salary) -> None:
    assert parse_salary(text, indian=True) == expected


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "Competitive",
        "Grade 10",
        "As per norms",
        "10",
        "900 crore",
        "9" * 1_100_000 + " l",
    ],
    ids=["none", "empty", "word", "grade", "norms", "bare", "too-much", "too-long"],
)
def test_parse_salary_indian_none(text: str | None) -> None:
    assert parse_salary(text, indian=True) is None


def test_parse_salary_reads_indian_units_only_when_asked() -> None:
    assert parse_salary("12 LPA") == Salary(D(12), D(12), None, "hour")
