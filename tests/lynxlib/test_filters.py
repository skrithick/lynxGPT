"""Filters as data: one definition drives model tools, query parameters and SQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from example import FILTERS, Listing
from starlette.datastructures import QueryParams

from lynxlib.core.errors import ValidationFailed
from lynxlib.search.filters import FilterDef, FilterSet, equals

EXPECTED = {
    "company",
    "location",
    "job_type",
    "skills_all",
    "remote",
    "country",
    "min_salary",
    "posted_after",
    "site",
    "include_inactive",
}


def test_schema_has_every_filter() -> None:
    schema = FILTERS.json_schema()
    props = schema["properties"]
    assert schema["type"] == "object"
    assert set(props) == {f.name for f in FILTERS.filters} == EXPECTED
    assert all(p["description"] for p in props.values())
    assert props["skills_all"] == {
        "type": "array",
        "items": {"type": "string"},
        "description": "Must list all of these",
    }
    assert props["posted_after"]["format"] == "date"
    assert set(FILTERS.json_schema(omit=("job_type",))["properties"]) == EXPECTED - {"job_type"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"company": "  Acme "}, {"company": "Acme"}),
        ({"company": None, "location": ""}, {}),
        ({"company": "   "}, {}),
        ({"skills_all": "python, sql"}, {"skills_all": ["python", "sql"]}),
        ({"skills_all": ["a", " "]}, {"skills_all": ["a"]}),
        ({"remote": "true"}, {"remote": True}),
        ({"remote": False}, {"remote": False}),
        ({"min_salary": "5000"}, {"min_salary": 5000}),
        ({"posted_after": "2026-01-02"}, {"posted_after": datetime(2026, 1, 2, tzinfo=UTC)}),
        # A time is dropped: the date means its midnight in UTC.
        (
            {"posted_after": "2026-01-02T23:00+05:00"},
            {"posted_after": datetime(2026, 1, 2, tzinfo=UTC)},
        ),
        (
            {"posted_after": datetime(2026, 1, 2, 3)},  # noqa: DTZ001  (without a zone)
            {"posted_after": datetime(2026, 1, 2, 3, tzinfo=UTC)},
        ),
        ({"unknown": 1, "query": "x"}, {}),
    ],
)
def test_parse(raw: dict[str, Any], expected: dict[str, Any]) -> None:
    assert FILTERS.parse(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        {"remote": "maybe"},
        {"min_salary": "lots"},
        {"min_salary": 1.5},
        {"min_salary": float("inf")},
        {"min_salary": 10**30},
        {"min_salary": "9" * 5000},
        {"posted_after": "yesterday"},
        {"posted_after": datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5)))},
        {"skills_all": [1, 2]},
        {"skills_all": ["a"] * 101},
        {"skills_all": ["a\0"]},
        {"company": ["a"]},
        {"company": "a\0b"},
        {"company": "a\ud800"},
        {"company": 10**5000},
        {"country": True},
    ],
)
def test_parse_rejects(raw: dict[str, Any]) -> None:
    with pytest.raises(ValidationFailed):
        FILTERS.parse(raw)


def test_from_query() -> None:
    params = QueryParams("skills_all=a&skills_all=b,c&remote=1&company=x&other=1")
    assert FILTERS.from_query(params.getlist) == {
        "skills_all": ["a", "b", "c"],
        "remote": True,
        "company": "x",
    }


def test_where_is_active_only_unless_asked() -> None:
    assert len(FILTERS.where({}, Listing)) == 1
    assert len(FILTERS.where({"include_inactive": True}, Listing)) == 0
    assert len(FILTERS.where({"company": "a", "remote": True}, Listing)) == 3


def test_is_narrowed() -> None:
    assert not FILTERS.is_narrowed({})
    assert not FILTERS.is_narrowed({"include_inactive": False})
    assert FILTERS.is_narrowed({"include_inactive": True})
    assert FILTERS.is_narrowed({"company": "a"})


@pytest.mark.parametrize("name", ["include_inactive", "query", "sort", "company"])
def test_a_filter_name_is_used_once(name: str) -> None:
    company = FilterDef("company", "str", "d", equals(Listing.company))
    with pytest.raises(ValueError, match=name):
        FilterSet((company, FilterDef(name, "str", "d", equals(Listing.title))))
