"""Keyword and semantic search, one record, the change feed, and the same as tools."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from example import FILTERS, SEARCH, Listing, ListingChange
from sqlalchemy import func, insert, select, text
from trigram import ensure_trigram, trigram  # noqa: F401  (`trigram` is a fixture)

from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import LLMCallError, ValidationFailed
from lynxlib.db import Database
from lynxlib.llm.fake import FakeLLM
from lynxlib.llm.tools import Tool, ToolResult
from lynxlib.registry.models import Site
from lynxlib.search.queries import (
    STOP_WORDS,
    SemanticUnavailable,
    get_record,
    keyword_search,
    recent_changes,
    semantic_search,
)
from lynxlib.search.settings import SearchSettings
from lynxlib.search.tools import search_tools

pytestmark = pytest.mark.usefixtures("trigram")

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = SearchSettings(_env_file=None)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


async def add_site(db: Database, slug: str) -> int:
    async with db.session() as s, s.begin():
        site = Site(slug=slug, name=slug.title(), url=f"https://{slug}.test")
        s.add(site)
        await s.flush()
        return site.id


async def add_listing(
    db: Database,
    site_id: int,
    record_id: str,
    title: str,
    now: datetime,
    *,
    llm: FakeLLM | None = None,
    **kw: Any,
) -> None:
    """A stored listing; with `llm`, embedded from its own title and description."""
    kw.setdefault("company", "Acme")
    kw.setdefault("first_seen_at", now)
    if llm is not None:
        text = f"{title} {kw.get('description', '')}"
        [kw["embedding"]] = await llm.embed([text], task="document")
        kw.setdefault("embedded_with", llm.embed_id)
    async with db.session() as s, s.begin():
        s.add(
            Listing(
                id=record_id,
                site_id=site_id,
                title=title,
                url=f"https://x.test/{record_id}",
                content_hash=record_id,
                last_seen_at=now,
                updated_at=now,
                **kw,
            )
        )


async def add_change(
    db: Database, record_id: str, site_id: int, kind: str, at: datetime, diff: dict[str, Any]
) -> None:
    values = {"record_id": record_id, "site_id": site_id, "kind": kind, "diff": diff}
    async with db.session() as s, s.begin():
        await s.execute(insert(ListingChange).values(**values, created_at=at))


@pytest.fixture
async def world(db: Database, llm: FakeLLM, clock: FixedClock) -> dict[str, int]:
    """Two sites; records j1..j3 active, j4 inactive, all embedded."""
    now = clock.now()
    acme, beta = await add_site(db, "acme"), await add_site(db, "beta")
    await add_listing(
        db,
        acme,
        "j1",
        "Senior Python Developer",
        now,
        llm=llm,
        location="Berlin, Germany",
        job_type="FULL_TIME",
        skills=["Python", "SQL"],
        remote=True,
        country="DE",
        salary_max=120000,
        posted_at=now - timedelta(days=10),
        description="Build python services for our platform",
    )
    await add_listing(
        db,
        acme,
        "j2",
        "Python",
        now,
        llm=llm,
        posted_at=now - timedelta(days=1),
        description="Scripting role",
    )
    await add_listing(
        db,
        beta,
        "j3",
        "Data Analyst",
        now,
        llm=llm,
        company="Beta",
        location="London, UK",
        job_type="PART_TIME",
        skills=["SQL", "Excel"],
        country="GB",
        salary_min=40000,
        first_seen_at=now - timedelta(days=3),
        description="Analyse data",
    )
    await add_listing(
        db, acme, "j4", "Python Tester", now, llm=llm, is_active=False, description="Old role"
    )
    return {"acme": acme, "beta": beta}


async def ids(db: Database, query: str = "", **filters: Any) -> list[str]:
    parsed = FILTERS.parse(filters)
    page = await keyword_search(db, SEARCH, query, parsed, limit=50, sort="newest")
    return [i["id"] for i in page.items]


# --- the stand-in for pg_trgm ---------------------------------------------------------------------


async def test_trigrams_score_as_documented(db: Database) -> None:
    # The examples in pg_trgm's documentation.
    query = select(func.similarity("word", "two words"), func.word_similarity("word", "two words"))
    async with db.read() as s:
        whole, within = (await s.execute(query)).one()
    assert (round(whole, 4), round(within, 4)) == (0.3636, 0.8)


async def test_no_stand_in_on_a_configured_server(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = text("SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm'")
    async with db.read() as s:
        real = await s.scalar(available)
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://elsewhere/test")
    if real:
        assert await ensure_trigram(db) == "pg_trgm"
    else:
        with pytest.raises(pytest.fail.Exception, match="TEST_DATABASE_URL"):
            await ensure_trigram(db)


# --- filters on the database ----------------------------------------------------------------------

CASES: list[tuple[dict[str, Any], set[str]]] = [
    ({}, {"j1", "j2", "j3"}),
    ({"company": "acm"}, {"j1", "j2"}),
    ({"location": "BERLIN"}, {"j1"}),
    ({"job_type": "Full-time"}, {"j1"}),
    ({"job_type": "part time"}, {"j3"}),
    ({"job_type": "123"}, set()),
    ({"skills_all": ["python", "SQL"]}, {"j1"}),
    ({"skills_all": ["sql"]}, {"j1", "j3"}),
    ({"skills_all": ["rust"]}, set()),
    ({"remote": True}, {"j1"}),
    ({"remote": False}, {"j2", "j3"}),
    ({"country": "de"}, {"j1"}),
    ({"min_salary": 100000}, {"j1"}),
    ({"min_salary": 30000}, {"j1", "j3"}),
    ({"min_salary": 10**18}, set()),
    ({"posted_after": "2026-01-03"}, {"j2"}),
    ({"posted_after": "2025-12-30"}, {"j2", "j3"}),
    ({"posted_after": "0001-01-01"}, {"j1", "j2", "j3"}),
    ({"posted_after": "9999-12-31"}, set()),
    ({"site": "beta"}, {"j3"}),
    ({"include_inactive": True}, {"j1", "j2", "j3", "j4"}),
    ({"company": "acme", "remote": True, "country": "DE"}, {"j1"}),
]


@pytest.mark.parametrize(("filters", "expected"), CASES)
async def test_each_filter(
    db: Database, world: dict[str, int], filters: dict[str, Any], expected: set[str]
) -> None:
    assert set(await ids(db, **filters)) == expected


def test_every_filter_has_a_case() -> None:
    assert {name for filters, _ in CASES for name in filters} == {f.name for f in FILTERS.filters}


@pytest.mark.parametrize("mark", ["%", "_", "\\"])
async def test_pattern_characters_in_a_filter_match_literally(
    db: Database, clock: FixedClock, mark: str
) -> None:
    sid = await add_site(db, "solo")
    await add_listing(db, sid, "with", "One", clock.now(), company=f"A{mark}B")
    await add_listing(db, sid, "without", "Two", clock.now(), company="AxxB")
    assert await ids(db, company=mark) == ["with"]
    assert await ids(db, company=f"a{mark}b") == ["with"]


# --- keyword search -------------------------------------------------------------------------------


async def test_ranking_total_and_paging(db: Database, world: dict[str, int]) -> None:
    page = await keyword_search(db, SEARCH, "python", {}, limit=1)
    assert [i["id"] for i in page.items] == ["j2"]
    assert page.total == 2
    assert set(page.items[0]) == {"id", "title", "site", "is_active", *SEARCH.summary}
    assert page.items[0]["site"] == "acme"
    second = await keyword_search(db, SEARCH, "python", {}, limit=1, offset=1)
    assert [i["id"] for i in second.items] == ["j1"]
    excluded = await keyword_search(db, SEARCH, "python", {}, limit=5, exclude_ids=["j2"])
    assert ([i["id"] for i in excluded.items], excluded.total) == (["j1"], 1)


async def test_a_huge_list_of_ids_to_leave_out(db: Database, world: dict[str, int]) -> None:
    left_out = ["j2", "bad\0id", *(f"x{i}" for i in range(40_000))]
    page = await keyword_search(db, SEARCH, "python", {}, limit=5, exclude_ids=left_out)
    assert [i["id"] for i in page.items] == ["j1"]
    near = await semantic_search(db, FakeLLM(), SEARCH, "python", {}, limit=5, exclude_ids=left_out)
    assert {i["id"] for i in near.items} == {"j1", "j3"}


async def test_snippet(db: Database, world: dict[str, int]) -> None:
    page = await keyword_search(db, SEARCH, "python", {}, limit=5, snippet_chars=5)
    assert {i["snippet"] for i in page.items} == {"Build", "Scrip"}


async def test_a_typo_still_finds(db: Database, world: dict[str, int]) -> None:
    page = await keyword_search(db, SEARCH, "pythn", {}, limit=5)
    # word similarity: the typo also matches the word inside a longer title
    assert {i["id"] for i in page.items} == {"j1", "j2"}


async def test_a_loosely_matched_column(db: Database, world: dict[str, int]) -> None:
    assert await ids(db, "betta") == ["j3"]


async def test_newest_sort_and_empty_query(db: Database, world: dict[str, int]) -> None:
    assert await ids(db) == ["j2", "j3", "j1"]
    assert await ids(db, "python") == ["j2", "j1"]
    assert (await keyword_search(db, SEARCH, "zzzzqqq", {}, limit=5)).total == 0


async def test_any_word_is_accepted_when_no_record_has_all(
    db: Database, world: dict[str, int]
) -> None:
    every = await keyword_search(db, SEARCH, "python", {}, limit=10)
    page = await keyword_search(db, SEARCH, "python zzzqqq yyyxxx", {}, limit=10)
    assert {i["id"] for i in page.items} == {i["id"] for i in every.items}
    assert (await keyword_search(db, SEARCH, "zzzqqq yyyxxx", {}, limit=10)).items == []
    forced = await keyword_search(db, SEARCH, "python zzzqqq", {"country": "XX"}, limit=10)
    assert forced.items == []


async def test_the_any_word_fallback_ranks_by_title(db: Database, clock: FixedClock) -> None:
    sid = await add_site(db, "solo")
    now = clock.now()
    await add_listing(db, sid, "title", "Welder", now - timedelta(days=9))
    await add_listing(
        db, sid, "text", "Office Manager", now, description="Hires a welder. " + "Welder. " * 30
    )
    page = await keyword_search(db, SEARCH, "welder zzzqqq", {}, limit=5)
    assert [i["id"] for i in page.items] == ["title", "text"]


async def test_past_the_last_page_stays_empty(db: Database, world: dict[str, int]) -> None:
    both = await keyword_search(db, SEARCH, "data analyst", {}, limit=5)
    assert [i["id"] for i in both.items] == ["j3"]
    past = await keyword_search(db, SEARCH, "data analyst", {}, limit=5, offset=5)
    assert past.items == []
    # With no record holding every word, the later pages are of those holding any.
    loose = await keyword_search(db, SEARCH, "python zzzqqq", {}, limit=1, offset=1)
    assert len(loose.items) == 1


@pytest.mark.parametrize("word", ["intern", "Interns", "internship", "INTERNSHIPS"])
async def test_every_word_of_a_group_finds_them_all_first(
    db: Database, clock: FixedClock, word: str
) -> None:
    sid = await add_site(db, "solo")
    now = clock.now()
    await add_listing(db, sid, "title1", "Software Intern", now)
    await add_listing(db, sid, "title2", "Summer Internship 2027", now)
    await add_listing(db, sid, "title3", "Interim Engineering Intern_2027_HW", now)
    await add_listing(db, sid, "other", "Tax Analyst, International, International Tax", now)
    await add_listing(db, sid, "text1", "Summer Analyst", now, description="A ten week internship.")
    await add_listing(db, sid, "text2", "Graduate Analyst", now, description="Hiring an intern.")
    await add_listing(db, sid, "none", "Data Analyst", now, description="Build dashboards.")
    page = await keyword_search(db, SEARCH, word, {}, limit=10)
    found = [i["id"] for i in page.items]
    assert set(found[:3]) == {"title1", "title2", "title3"}
    assert {"text1", "text2"} <= set(found)
    assert "none" not in found


async def test_a_group_of_words_that_stem(db: Database, clock: FixedClock) -> None:
    sid = await add_site(db, "solo")
    await add_listing(db, sid, "a", "Nursing", clock.now())
    await add_listing(db, sid, "b", "Carers wanted", clock.now())
    await add_listing(db, sid, "c", "Fitter", clock.now())
    st = replace(SEARCH, synonyms=(("nursing", "carers"), ("welder", "fitter")))
    # "nurse" has the stem of "nursing", so it is a word of the group too.
    for word in ("nursing", "carers", "nurse"):
        page = await keyword_search(db, st, word, {}, limit=10)
        assert {i["id"] for i in page.items} == {"a", "b"}, word
    page = await keyword_search(db, st, "welder", {}, limit=10)
    assert [i["id"] for i in page.items] == ["c"]


async def test_the_stop_words_are_those_of_the_text_search(db: Database) -> None:
    words = sorted(STOP_WORDS)
    query = text(
        "SELECT w FROM unnest(cast(:words AS text[])) AS w "
        "WHERE numnode(plainto_tsquery('english', w)) > 0"
    )
    async with db.read() as s:
        kept = (await s.execute(query, {"words": words})).scalars().all()
    assert (len(words), kept) == (127, [])


@pytest.mark.parametrize(
    "query",
    [
        "'intern'",
        "intern's \"internship",
        "http://x.test/a'intern",
        "a'b:*&|!()<-> intern",
        "\\'intern'\\ -internship or \"intern",
        "<a href='intern'> intern@intern.test ''",
        "intern " * 140,
    ],
)
async def test_no_word_can_break_the_query(db: Database, world: dict[str, int], query: str) -> None:
    await keyword_search(db, SEARCH, query, {}, limit=5)


@pytest.mark.parametrize(
    "query",
    [
        "-" * 40 + "a",
        "- " * 499 + "a",
        *(
            (unit * 500)[:990] + " a"
            for unit in ("-!", "-(", "-)", "-&", "-|", "-<", "-\t", "-\u00a0", "-\u3000", "-\u180e")
        ),
        "a " + "- ( ! -" * 90 + " b",
        '-"' * 400 + "a",
        '- "a b" ' * 100,
        "- or -" * 100 + "a",
        "-a " * 333,
        "a-b-" * 249,
        "-intern " * 120,
    ],
)
async def test_no_run_of_dashes_is_too_deep(
    db: Database, world: dict[str, int], query: str
) -> None:
    await keyword_search(db, SEARCH, query, {}, limit=5)


async def test_exclusions_and_hyphenated_words(db: Database, clock: FixedClock) -> None:
    sid = await add_site(db, "solo")
    # Titles that nothing below is loosely like, so only the text search matches.
    for record_id, title, description in (
        ("py", "Backend Engineer", "A full-stack developer writing python"),
        ("java", "Platform Engineer", "A developer writing java"),
    ):
        await add_listing(db, sid, record_id, title, clock.now(), description=description)
    assert await ids(db, "developer -java") == ["py"]
    assert await ids(db, "full-stack") == ["py"]


@pytest.mark.parametrize("dash", [" - ", " -- ", " - - ", " -!-", "--", " \u2013 - ", " -"])
async def test_dashes_that_exclude_nothing_are_spaces(
    db: Database, clock: FixedClock, dash: str
) -> None:
    sid = await add_site(db, "solo")
    await add_listing(db, sid, "n1", "Engineer Backend", clock.now(), description="remote")
    query = f"engineer{dash}backend" if dash != " -" else "engineer backend -"
    assert await ids(db, query) == ["n1"]


async def test_an_exclusion_is_not_undone_by_looser_matching(
    db: Database, clock: FixedClock
) -> None:
    sid = await add_site(db, "solo")
    await add_listing(db, sid, "j", "Java Developer", clock.now(), description="writes java")
    await add_listing(db, sid, "p", "Python Developer", clock.now(), description="writes python")
    assert await ids(db, "developer -java") == ["p"]
    assert await ids(db, "cobol wizard -java") == []


async def test_a_search_of_only_stop_words_still_runs(db: Database, world: dict[str, int]) -> None:
    assert (await keyword_search(db, SEARCH, "the", {}, limit=10)).items == []


@pytest.mark.parametrize(
    "bad",
    [
        {"query": "a\0b"},
        {"query": "a\ud800"},
        {"query": "x" * 1001},
        {"limit": -1},
        {"limit": 2**40},
        {"offset": -1},
        {"offset": 2**70},
        {"snippet_chars": -1},
    ],
)
async def test_unusable_arguments_are_refused(db: Database, bad: dict[str, Any]) -> None:
    args: dict[str, Any] = {"query": "x", "limit": 5, **bad}
    query = args.pop("query")
    with pytest.raises(ValidationFailed):
        await keyword_search(db, SEARCH, query, {}, **args)


@pytest.mark.parametrize(
    "bad",
    [
        {"title": "headline"},
        {"vector": "title"},
        {"summary": ("company", "nope")},
        {"summary": ("embedding",)},
        {"summary": ("search_vector",)},
        {"newest": ()},
        {"fuzzy": ("nope",)},
        {"body": "nope"},
        {"detail": ("nope",)},
        {"detail": ("embedding",)},
        {"detail": ("search_vector",)},
        {"synonyms": (("intern",),)},
        {"synonyms": (("intern", "two words"),)},
        {"synonyms": (("intern", "it's"),)},
        {"synonyms": (("intern", ""),)},
        {"synonyms": (("intern", "trainee"), ("Trainee", "junior"))},
        {"synonyms": (("the", "welder"),)},
        {"synonyms": (("welder", "Will"),)},
    ],
)
def test_a_search_type_is_checked(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        replace(SEARCH, **bad)


# --- semantic search ------------------------------------------------------------------------------


async def test_semantic_unfiltered_and_filtered(
    db: Database, world: dict[str, int], llm: FakeLLM
) -> None:
    query = "Data Analyst Analyse data"
    page = await semantic_search(db, llm, SEARCH, query, {}, limit=2)
    assert page.items[0]["id"] == "j3"
    assert len(page.items) == page.total == 2
    assert set(page.items[0]) == {"id", "title", "site", "is_active", *SEARCH.summary}
    assert "j4" not in {i["id"] for i in page.items}
    narrowed = await semantic_search(db, llm, SEARCH, query, {"country": "DE"}, limit=5)
    assert [i["id"] for i in narrowed.items] == ["j1"]
    excluded = await semantic_search(
        db, llm, SEARCH, "Data Analyst", {}, limit=5, exclude_ids=["j3"]
    )
    assert "j3" not in {i["id"] for i in excluded.items}
    assert (await semantic_search(db, llm, SEARCH, "  ", {}, limit=5)).total == 3


async def test_rows_of_another_model_are_not_found(
    db: Database, world: dict[str, int], llm: FakeLLM, clock: FixedClock
) -> None:
    await add_listing(
        db, world["acme"], "old", "Data Analyst", clock.now(), llm=llm, embedded_with="other"
    )
    for filters in ({}, {"company": "acme"}):
        page = await semantic_search(db, llm, SEARCH, "Data Analyst", filters, limit=10)
        assert page.items and "old" not in {i["id"] for i in page.items}


async def test_semantic_unavailable(db: Database, world: dict[str, int], llm: FakeLLM) -> None:
    llm.enabled = False
    with pytest.raises(SemanticUnavailable):
        await semantic_search(db, llm, SEARCH, "x", {}, limit=3)


@pytest.mark.parametrize(
    ("error", "raised"),
    [(LLMCallError("down"), SemanticUnavailable), (TypeError("bug"), TypeError)],
)
async def test_only_the_models_failures_mean_unavailable(
    db: Database,
    llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    raised: type[Exception],
) -> None:
    async def fail(*_args: object, **_kw: object) -> None:
        raise error

    monkeypatch.setattr(llm, "embed", fail)
    with pytest.raises(raised) as caught:
        await semantic_search(db, llm, SEARCH, "x", {}, limit=3)
    if isinstance(error, LLMCallError):  # the provider's words are not for users
        assert "down" not in str(caught.value)


async def test_semantic_unavailable_without_vectors(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    sid = await add_site(db, "solo")
    await add_listing(db, sid, "n1", "No vector", clock.now())
    await add_listing(db, sid, "n2", "Old vector", clock.now(), llm=llm, embedded_with="other")
    for filters in ({}, {"remote": True}):
        with pytest.raises(SemanticUnavailable, match="embedding"):
            await semantic_search(db, llm, SEARCH, "x", filters, limit=3)


# --- one record and the change feed ---------------------------------------------------------------


async def test_get_record_and_recent_changes(
    db: Database, world: dict[str, int], clock: FixedClock
) -> None:
    now = clock.now()
    acme, beta = world["acme"], world["beta"]
    await add_change(db, "j1", acme, "added", now - timedelta(days=2), {})
    await add_change(db, "j1", acme, "updated", now - timedelta(days=1), {"title": "x" * 50})
    await add_change(db, "j3", beta, "removed", now, {})
    record = await get_record(db, SEARCH, "j1", text_max=10)
    assert record is not None
    assert (record["site"], record["country"]) == ("acme", "DE")
    assert not {"embedding", "search_vector"} & set(record)
    assert [c["kind"] for c in record["changes"]] == ["updated", "added"]
    assert record["changes"][0]["diff"]["title"] == "x" * 10 + "…"
    assert record["changes"][0]["created_at"] == now - timedelta(days=1)
    one = await get_record(db, SEARCH, "j1", changes_limit=1)
    assert one is not None and len(one["changes"]) == 1
    for missing in ("missing", "j\0", "\ud800", "x" * 10_000):
        assert await get_record(db, SEARCH, missing) is None

    feed = await recent_changes(db, SEARCH, limit=10)
    assert [c["kind"] for c in feed] == ["removed", "updated", "added"]
    assert (feed[0]["record_id"], feed[0]["title"], feed[0]["site"]) == (
        "j3",
        "Data Analyst",
        "beta",
    )
    assert feed[0]["company"] == "Beta"
    assert [c["kind"] for c in await recent_changes(db, SEARCH, kind="added", limit=10)] == [
        "added"
    ]
    assert len(await recent_changes(db, SEARCH, site="acme", limit=10)) == 2
    since = now - timedelta(hours=12)
    assert len(await recent_changes(db, SEARCH, since=since, limit=10)) == 1
    trimmed = await recent_changes(db, SEARCH, kind="updated", limit=10, text_max=3)
    assert trimmed[0]["diff"]["title"] == "xxx…"
    for bad in ({"limit": -1}, {"limit": 1, "site": "a\0"}, {"limit": 1, "kind": "\ud800"}):
        with pytest.raises(ValidationFailed):
            await recent_changes(db, SEARCH, **bad)


# --- tools ----------------------------------------------------------------------------------------


def make_tools(db: Database, llm: FakeLLM, clock: FixedClock, **kw: Any) -> dict[str, Tool]:
    kw.setdefault("settings", SETTINGS)
    kw.setdefault("noun", "listing")
    tools = search_tools(SEARCH, db=db, llm=llm, clock=clock, **kw)
    return {t.spec.name: t for t in tools}


def said(result: ToolResult) -> dict[str, Any]:
    return dict(json.loads(result.content))


async def test_tool_names_and_arguments(db: Database, llm: FakeLLM, clock: FixedClock) -> None:
    tools = make_tools(db, llm, clock, omit=("job_type",))
    assert set(tools) == {"search_listings", "semantic_search", "get_listing", "recent_changes"}
    for name in ("search_listings", "semantic_search"):
        params = tools[name].spec.parameters
        assert set(params["properties"]) >= {"query", *EXPECTED_FILTERS}
        assert "job_type" not in params["properties"]
        assert params["required"] == ["query"]
    assert "listings" in tools["search_listings"].spec.description
    assert tools["get_listing"].spec.parameters["required"] == ["id"]
    assert set(tools["recent_changes"].spec.parameters["properties"]) == {"kind", "site", "days"}
    with pytest.raises(ValueError, match="nope"):
        make_tools(db, llm, clock, omit=("nope",))
    with pytest.raises(ValueError, match="noun"):
        make_tools(db, llm, clock, noun="a listing")


EXPECTED_FILTERS = {f.name for f in FILTERS.filters} - {"job_type"}


async def test_search_tool(
    db: Database, world: dict[str, int], llm: FakeLLM, clock: FixedClock
) -> None:
    tool = make_tools(db, llm, clock)["search_listings"]
    result = await tool.run({"query": "python", "remote": True})
    assert (result.ids, result.count, result.total, result.error) == (["j1"], 1, 1, None)
    assert said(result) == {
        "total": 1,
        "listings": [
            {
                "id": "j1",
                "title": "Senior Python Developer",
                "company": "Acme",
                "location": "Berlin, Germany",
                "url": "https://x.test/j1",
                "salary_text": None,
                "posted_at": "2025-12-26",
                "remote": True,
                "snippet": "Build python services for our platform",
            }
        ],
    }
    assert result.items[0]["site"] == "acme"
    capped = SETTINGS.model_copy(update={"chat_result_limit": 1, "chat_snippet_chars": 5})
    one = await make_tools(db, llm, clock, settings=capped)["search_listings"].run({"query": ""})
    assert (one.count, one.total) == (1, 3)
    assert said(one)["listings"][0]["snippet"] == "Scrip"


async def test_forced_filters_ids_left_out_and_omitted_filters(
    db: Database, world: dict[str, int], llm: FakeLLM, clock: FixedClock
) -> None:
    tools = make_tools(
        db,
        llm,
        clock,
        forced_filters={"site": "acme"},
        exclude_ids=("j1",),
        omit=("job_type",),
    )
    for name in ("search_listings", "semantic_search"):
        result = await tools[name].run({"query": "python", "site": "beta", "job_type": "part time"})
        assert result.ids == ["j2"], name
    with pytest.raises(ValidationFailed):
        make_tools(db, llm, clock, forced_filters={"remote": "maybe"})


async def test_get_and_changes_tools(
    db: Database, world: dict[str, int], llm: FakeLLM, clock: FixedClock
) -> None:
    now = clock.now()
    for days in (40, 3, 2, 1):
        await add_change(db, "j1", world["acme"], "updated", now - timedelta(days=days), {})
    tools = make_tools(db, llm, clock)
    got = await tools["get_listing"].run({"id": " j1 "})
    assert (got.ids, got.count, got.error) == (["j1"], 1, None)
    assert said(got)["title"] == "Senior Python Developer"
    assert said(got)["skills"] == ["Python", "SQL"]
    assert "skills" not in (await tools["search_listings"].run({"query": "python"})).items[0]
    assert said(got)["changes"] == [
        {"kind": "updated", "at": at} for at in ("2026-01-04", "2026-01-03", "2026-01-02")
    ]
    week = await tools["recent_changes"].run({})
    assert (week.count, week.ids) == (3, ["j1"] * 3)
    first = said(week)["changes"][0]
    assert (first["listing_id"], first["kind"], first["at"]) == ("j1", "updated", "2026-01-04")
    assert (first["title"], first["url"]) == ("Senior Python Developer", "https://x.test/j1")
    assert (await tools["recent_changes"].run({"days": 10**30, "site": "acme"})).count == 4
    assert (await tools["recent_changes"].run({"site": "beta"})).count == 0


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("search_listings", []),
        ("search_listings", {"query": 5}),
        ("search_listings", {"query": "x", "sort": "random"}),
        ("search_listings", {"query": "x", "remote": "maybe"}),
        ("search_listings", {"query": "x\0"}),
        ("semantic_search", {"query": " "}),
        ("semantic_search", {}),
        ("get_listing", {}),
        ("get_listing", {"id": "missing"}),
        ("recent_changes", {"days": -1}),
        ("recent_changes", {"days": "7"}),
        ("recent_changes", {"kind": "exploded"}),
    ],
)
async def test_bad_tool_calls_are_answered_not_raised(
    db: Database, llm: FakeLLM, clock: FixedClock, name: str, args: Any
) -> None:
    result = await make_tools(db, llm, clock)[name].run(args)
    assert result.error and said(result) == {"error": result.error}
    assert result.count == 0


async def test_tools_that_cannot_search_say_so(
    db: Database, llm: FakeLLM, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = make_tools(db, llm, clock)
    llm.enabled = False
    result = await tools["semantic_search"].run({"query": "x"})
    assert result.error == "Semantic search is unavailable right now; use search_listings instead."

    def crash() -> None:
        raise RuntimeError("secret")

    monkeypatch.setattr(db, "read", crash)
    result = await tools["get_listing"].run({"id": "j1"})
    assert result.error == "the tool failed; try a different query"


async def test_only_the_callers_mistakes_reach_the_model(
    db: Database,
    llm: FakeLLM,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def wrong_size(*_args: object, **_kw: object) -> list[list[float]]:
        return [[1.0]]

    monkeypatch.setattr(llm, "embed", wrong_size)
    tools = make_tools(db, llm, clock)
    result = await tools["semantic_search"].run({"query": "x"})
    assert result.error == "the tool failed; try a different query"
    assert "LLM_EMBED_DIM" not in result.content
    assert "LLM_EMBED_DIM" in str([r.__dict__ for r in caplog.records])

    async def down(*_args: object, **_kw: object) -> list[list[float]]:
        raise LLMCallError("provider down")

    caplog.clear()
    monkeypatch.setattr(llm, "embed", down)
    result = await tools["semantic_search"].run({"query": "x"})
    assert result.error == "Semantic search is unavailable right now; use search_listings instead."
    [logged] = [r for r in caplog.records if r.name.endswith("search")]
    assert logged.levelname == "WARNING" and "provider down" in str(logged.__dict__)


# 4 and 6: what a forced filter may be, and what a model cannot undo


@pytest.mark.parametrize(
    "forced",
    [
        {"sitee": "acme"},
        {"site": ""},
        {"site": "  "},
        {"site": None},
        {"skills_all": []},
        {"skills_all": " , "},
    ],
)
def test_a_forced_filter_that_would_not_restrict_is_refused(
    db: Database, llm: FakeLLM, clock: FixedClock, forced: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match=next(iter(forced))):
        make_tools(db, llm, clock, forced_filters=forced)


async def test_the_model_cannot_bring_back_inactive_records(
    db: Database, world: dict[str, int], llm: FakeLLM, clock: FixedClock
) -> None:
    asked = {"query": "tester", "include_inactive": True}
    for kw in ({"forced_filters": {"include_inactive": False}}, {"omit": ("include_inactive",)}):
        tools = make_tools(db, llm, clock, **kw)
        for name in ("search_listings", "semantic_search"):
            result = await tools[name].run(asked)
            assert not result.error and "j4" not in result.ids, (kw, name)
    offered = tools["search_listings"].spec.parameters["properties"]
    assert "include_inactive" not in offered
    assert "j4" in (await make_tools(db, llm, clock)["search_listings"].run(asked)).ids


# --- imports --------------------------------------------------------------------------------------


def test_importing_the_settings_defines_no_tables() -> None:
    code = (
        "import lynxlib.search, lynxlib.search.settings;"
        "from lynxlib.db import Base;"
        "assert not Base.metadata.tables, list(Base.metadata.tables)"
    )
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True)
