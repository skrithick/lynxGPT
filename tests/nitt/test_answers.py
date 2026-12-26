"""Cited answers about NITT: the model is a fake, the passages come from a real corpus."""

from __future__ import annotations

import base64
import json
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import LLM_UNAVAILABLE, LLMCallError, LLMQuotaError, LLMTimeoutError
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.llm import LLMClient, Purpose
from lynxlib.llm.client import OpenAIClient
from lynxlib.llm.fake import FakeLLM, hashed_embedding
from lynxlib.web.app import create_app
from nitt.answers import (
    PROMPT,
    in_present_terms,
    regulations_for,
    schedules_for,
    wants_recent_notices,
    wants_schedule,
)
from nitt.app import Nitt
from nitt.models import Notice, SitePage
from nitt.parse import notice_heading
from nitt.routes import router
from nitt.settings import NittSettings

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)
QUESTION = "When are the semester examination fees due at the institute?"
FEES = "The semester examination fees are due on Friday at the institute."


def stored(month: int, day: int) -> datetime:
    """A time as the tables hold it: naive UTC."""
    return datetime(2026, month, day, tzinfo=UTC).replace(tzinfo=None)


def settings_of(**values: Any) -> Settings:
    # Every passage is near enough, so that what a test seeds is what is found.
    return Settings(**{"rag_max_distance": 2.0, **values})


def nitt_of(
    db: Database,
    llm: LLMClient,
    *,
    clock: FixedClock | None = None,
    cache: Cache | None = None,
    **values: Any,
) -> Nitt:
    deps = Deps(settings_of(**values), db, cache or Cache.disabled(), llm, clock or FixedClock(NOW))
    return Nitt(deps)


@asynccontextmanager
async def client_of(nitt: Nitt) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(nitt.deps, mounts=[("nitt", router(nitt))])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api/nitt") as client:
        yield client


async def ask(nitt: Nitt, question: str, history: Any = None) -> httpx.Response:
    body: dict[str, Any] = {"question": question}
    if history is not None:
        body["history"] = history
    async with client_of(nitt) as client:
        return await client.post("/query", json=body)


async def add_notice(
    nitt: Nitt,
    number: int,
    title: str,
    text: str,
    *,
    published: datetime | None = None,
    seen: datetime | None = None,
) -> int:
    async with nitt.deps.db.session() as s:
        notice = Notice(
            canonical_url=f"https://www.nitt.edu/n/{number}",
            title=title,
            published_at=published,
            current_hash=f"h{number}",
            first_seen_at=seen or stored(12, 1),
            last_checked_at=seen or stored(12, 1),
        )
        s.add(notice)
        await s.flush()
        chunks = await nitt.corpus.embed(notice_heading(title, published), text)
        await nitt.corpus.replace(s, "notices", notice.id, chunks)
        await s.commit()
    return notice.id


async def add_page(
    nitt: Nitt, number: int, title: str, text: str, *, path: str | None = None
) -> int:
    async with nitt.deps.db.session() as s:
        page = SitePage(
            url=f"https://www.nitt.edu{path or f'/p/{number}'}",
            title=title,
            content_type="html",
            snapshot_key=f"pages/{number}.html",
            last_scraped_at=stored(12, 1),
        )
        s.add(page)
        await s.flush()
        await nitt.corpus.replace(s, "site_pages", page.id, await nitt.corpus.embed(title, text))
        await s.commit()
    return page.id


def generations(llm: FakeLLM) -> list[Any]:
    return llm.calls_for(Purpose.CHAT)


def queries(llm: FakeLLM, question: str) -> list[Any]:
    """The embedding calls made to search for `question`."""
    return [c for c in llm.calls_for(Purpose.EMBEDDING) if c.messages[0].content == question]


def test_the_wording_keeps_its_rules() -> None:
    for rule in (
        "never answer from general knowledge",
        "never cite one you didn't draw the answer from",
        "answer from the newest one that applies",
        "never add up or work out your own",
        "say which year's regulations they are",
        "Never work classes out from slot letters",
        "strictly newest first by date",
    ):
        assert rule in PROMPT.system
    assert PROMPT.rewrite == (
        "Rewrite the user's last question as one standalone search query about NIT Trichy, using "
        "the conversation only to resolve what it refers to, and to name the student's own "
        "programme and year or trimester, if they said it and the question does not name another. "
        "Reply with the query only."
    )
    assert PROMPT.no_answer == "I don't have enough information to answer that."


@pytest.mark.parametrize(
    "question",
    [
        "What are the latest notices?",
        "any new circulars",
        "recent announcements from the academic office",
    ],
)
def test_recent_notice_questions_are_detected(question: str) -> None:
    assert wants_recent_notices(question)


@pytest.mark.parametrize(
    "question",
    [
        "What are the library timings?",
        "notice period for hostel vacating",
        "latest placement statistics",
    ],
)
def test_other_questions_are_not(question: str) -> None:
    assert not wants_recent_notices(question)


async def test_an_answer_lists_only_what_it_cites_renumbered(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    await add_page(nitt, 1, "Hostels", "Hostel rooms are allotted in July.")
    llm.push("Rooms are allotted in July [2].")
    reply = await ask(nitt, QUESTION)
    assert reply.status_code == 200
    assert reply.json() == {
        "answer": "Rooms are allotted in July [1].",
        "sources": [{"type": "page", "title": "Hostels", "url": "https://www.nitt.edu/p/1"}],
    }
    [call] = generations(llm)
    system, user = call.messages
    assert system.content == PROMPT.system
    assert user.content.startswith("Today is 23 December 2026.\n\nContext:\n[1] Notice: Fees")
    assert user.content.endswith(f"\n\nQuestion: {QUESTION}")


async def test_a_cited_notice_is_of_type_notice(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].")
    assert (await ask(nitt, QUESTION)).json()["sources"] == [
        {"type": "notice", "title": "Fees", "url": "https://www.nitt.edu/n/1"}
    ]


async def test_nothing_found_makes_no_model_call(db: Database) -> None:
    llm = FakeLLM()
    reply = await ask(nitt_of(db, llm), QUESTION)
    assert reply.json() == {"answer": PROMPT.no_answer, "sources": []}
    assert generations(llm) == []


async def test_today_is_that_of_kolkata_and_a_new_day_is_answered_anew(db: Database) -> None:
    llm = FakeLLM()
    clock = FixedClock(datetime(2026, 12, 23, 18, 29, tzinfo=UTC))  # 23:59 there
    nitt = nitt_of(db, llm, clock=clock)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].", "Friday [1].")
    await ask(nitt, QUESTION)
    clock.advance(minutes=2)
    await ask(nitt, QUESTION)
    first, second = generations(llm)
    assert "Today is 23 December 2026." in first.messages[1].content
    assert "Today is 24 December 2026." in second.messages[1].content


async def test_a_follow_up_is_rewritten_before_the_search(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("How to register for the supplementary examinations", "Register on MIS [1]")
    history = [{"question": "When are the supplementary examinations?", "answer": "In May [1]"}]
    reply = await ask(nitt, "How do I register for them?", history)
    assert reply.json()["answer"] == "Register on MIS [1]"
    assert queries(llm, "How to register for the supplementary examinations")
    rewrite, answer = generations(llm)
    assert (rewrite.temperature, rewrite.max_output_tokens) == (0, 60)
    assert "Earlier in this conversation" in answer.messages[1].content
    assert "Question: How do I register for them?" in answer.messages[1].content


# --- "latest notices" -----------------------------------------------------------------------


async def add_ten_notices(nitt: Nitt) -> None:
    for day in range(1, 8):
        await add_notice(nitt, day, f"Dated {day}", f"Text {day}", published=stored(12, day))
    for number, seen in ((8, 1), (9, 3), (10, 2)):
        await add_notice(nitt, number, f"Undated {number}", f"Text {number}", seen=stored(11, seen))


def passages(prompt: str) -> list[str]:
    context = prompt.split("Context:\n", 1)[1].rsplit("\n\nQuestion:", 1)[0]
    return [p.split("\n")[0].rsplit(": ", 1)[1] for p in context.split("\n\n")]


async def test_latest_notices_adds_the_eight_newest_undated_last(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm, rag_max_distance=0.0)  # similarity finds nothing
    await add_ten_notices(nitt)
    llm.push("Here [1].")
    await ask(nitt, "What are the latest notices?")
    [call] = generations(llm)
    assert passages(call.messages[1].content) == [
        *(f"Dated {day}" for day in range(7, 0, -1)),
        "Undated 9",
    ]


async def test_other_questions_get_no_newest_notices(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm, rag_max_distance=0.0)
    await add_ten_notices(nitt)
    reply = await ask(nitt, "What are the library timings?")
    assert reply.json()["answer"] == PROMPT.no_answer


async def test_a_current_notice_on_the_matter_comes_before_older_ones(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm, rag_top_k=1)
    await add_notice(nitt, 1, "Fees", FEES, published=stored(1, 5))
    await add_notice(nitt, 2, "Fees now", FEES + " Pay on MIS.", published=stored(12, 5))
    await add_notice(nitt, 3, "Sports", "Badminton courts reopen.", published=stored(12, 6))
    llm.push("Friday [1].")
    await ask(nitt, FEES)
    [call] = generations(llm)
    assert passages(call.messages[1].content) == ["Fees now", "Fees"]


async def test_an_empty_reply_is_asked_for_again(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("", "Friday [1].")
    assert (await ask(nitt, QUESTION)).json()["answer"] == "Friday [1]."


async def test_latest_notices_never_puts_a_chunk_in_twice(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES, published=stored(12, 5))
    llm.push("Here [1].")
    await ask(nitt, "What are the latest notices?")  # newest and searched, both
    [call] = generations(llm)
    assert call.messages[1].content.count(FEES) == 1


async def test_a_follow_up_about_latest_notices_gets_them_too(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm, rag_max_distance=0.0)
    await add_notice(nitt, 1, "Fees", FEES, published=stored(12, 5))
    llm.push("latest notices from the examination office", "Fees [1].")
    history = [{"question": "Who sends notices from the examination office?", "answer": "COE"}]
    reply = await ask(nitt, "Any more of those?", history)
    assert reply.json()["answer"] == "Fees [1]."


# --- what the model is not paid for twice ---------------------------------------------------


async def test_a_repeated_question_is_answered_from_the_cache(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].")
    first = await ask(nitt, QUESTION)
    made = len(llm.calls)
    again = await ask(nitt, f"  {QUESTION.upper()} ")
    assert again.json() == first.json()
    assert len(llm.calls) == made  # no model and no embedding call


async def test_a_repeated_search_is_not_embedded_again(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].", "Friday [1].")
    await ask(nitt, QUESTION)
    await add_notice(nitt, 2, "Hostels", "Rooms are allotted in July.")  # a new corpus version
    await ask(nitt, QUESTION)
    assert len(generations(llm)) == 2
    assert len(queries(llm, QUESTION)) == 1


async def test_cached_answers_last_a_day(db: Database) -> None:
    now = [0.0]
    llm = FakeLLM()
    nitt = nitt_of(db, llm, cache=Cache(monotonic=lambda: now[0]))
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].", "Friday [1].")
    await ask(nitt, QUESTION)
    now[0] = timedelta(hours=24).total_seconds() - 1
    await ask(nitt, QUESTION)
    assert len(generations(llm)) == 1
    now[0] += 1
    await ask(nitt, QUESTION)
    assert len(generations(llm)) == 2


async def test_i_do_not_know_is_not_cached(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("The passages do not say.", "Friday [1].")
    await ask(nitt, QUESTION)
    assert (await ask(nitt, QUESTION)).json()["answer"] == "Friday [1]."


async def test_the_title_is_sent_once_for_each_source(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm, chunk_max_tokens=20)
    text = "\n\n".join(
        f"Paragraph {n} is about the examination fees of term {n}." for n in range(6)
    )
    await add_notice(nitt, 1, "Fees", text, published=stored(12, 5))
    llm.push("Friday [1].")
    await ask(nitt, QUESTION)
    prompt = generations(llm)[0].messages[1].content
    assert sum(f"Paragraph {n} " in prompt for n in range(6)) > 1  # several chunks
    assert prompt.count("Notice, issued 05 December 2026: Fees") == 1


class Provider:
    """In place of the SDK client: records the requests of the real `OpenAIClient`."""

    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))

    async def _chat(self, **request: Any) -> Any:
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        message = SimpleNamespace(content=self.reply, tool_calls=None)
        choice = SimpleNamespace(message=message, finish_reason="stop")
        return SimpleNamespace(choices=[choice], usage=None, model="m")

    async def close(self) -> None:
        pass


def embedded(request: httpx.Request) -> httpx.Response:
    """In place of the embedding provider."""
    asked = json.loads(request.content)
    vectors = [hashed_embedding(text, asked["output_dimension"]) for text in asked["input"]]
    data = [
        {"index": i, "embedding": base64.b64encode(struct.pack(f"<{len(v)}f", *v)).decode()}
        for i, v in enumerate(vectors)
    ]
    return httpx.Response(200, json={"data": data})


def real_client(provider: Provider) -> OpenAIClient:
    settings = settings_of(
        llm_enabled=True, llm_api_keys="test-key", llm_embed_api_keys="embed-key"
    )
    return OpenAIClient(
        settings,
        cache=Cache.disabled(),
        client_factory=lambda *_: provider,
        embed_transport=httpx.MockTransport(embedded),
    )


async def test_answers_have_an_output_limit_and_no_thinking(db: Database) -> None:
    provider = Provider("Friday [1].")
    nitt = nitt_of(db, real_client(provider))
    await add_notice(nitt, 1, "Fees", FEES)
    assert (await ask(nitt, QUESTION)).status_code == 200
    [request] = provider.requests
    assert request["max_tokens"] == 1024
    assert request["reasoning_effort"] == "none"
    assert request["temperature"] == 0.2


async def test_an_exhausted_daily_quota_is_not_retried(db: Database) -> None:
    provider = Provider(RuntimeError("secret-project: GenerateRequestsPerDay exceeded"))
    nitt = nitt_of(db, real_client(provider))
    await add_notice(nitt, 1, "Fees", FEES)
    reply = await ask(nitt, QUESTION)
    assert len(provider.requests) == 1
    assert reply.status_code == 429
    assert reply.json() == {"error": {"code": "llm_quota", "message": LLM_UNAVAILABLE}}


# --- while the model cannot be used ---------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (LLMCallError("secret provider text"), 502, "llm_error"),
        (LLMTimeoutError("secret provider text"), 504, "llm_timeout"),
        (LLMQuotaError("secret provider text"), 429, "llm_quota"),
    ],
)
async def test_an_outage_gives_the_fixed_message(
    db: Database, failure: Exception, status: int, code: str
) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push(failure)
    reply = await ask(nitt, QUESTION)
    assert reply.status_code == status
    assert reply.json() == {"error": {"code": code, "message": LLM_UNAVAILABLE}}


async def test_a_model_that_is_switched_off_gives_the_fixed_message(db: Database) -> None:
    reply = await ask(nitt_of(db, FakeLLM(enabled=False)), QUESTION)
    assert reply.status_code == 503
    assert reply.json() == {"error": {"code": "llm_disabled", "message": LLM_UNAVAILABLE}}


async def test_a_model_without_a_key_gives_the_fixed_message(db: Database) -> None:
    llm = OpenAIClient(settings_of(llm_enabled=True), cache=Cache.disabled())
    reply = await ask(nitt_of(db, llm), QUESTION)
    assert reply.status_code == 503
    assert reply.json() == {"error": {"code": "llm_unconfigured", "message": LLM_UNAVAILABLE}}


# --- streaming ------------------------------------------------------------------------------


async def test_a_streamed_answer_ends_in_the_body_of_the_plain_route(db: Database) -> None:
    llm = FakeLLM(["Due on **Friday** [1]."])
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    async with client_of(nitt) as client:
        reply = await client.post("/query/stream", json={"question": QUESTION})
        llm.push("Due on **Friday** [1].")
        plain = await client.post("/query", json={"question": QUESTION})
    events = []
    for event in reply.text.strip().split("\n\n"):
        name, data = event.split("\n")
        events.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    *pieces, last = events
    assert {name for name, _ in pieces} == {"text"}
    assert "".join(data["text"] for _, data in pieces) == "Due on **Friday** [1]."
    assert last == ("answer", plain.json())
    assert last[1]["sources"]


async def test_a_stream_that_cannot_start_is_an_ordinary_error(db: Database) -> None:
    llm = FakeLLM([LLMQuotaError("secret provider text")])
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    async with client_of(nitt) as client:
        failed = await client.post("/query/stream", json={"question": QUESTION})
        empty = await client.post("/query/stream", json={"question": ""})
    assert failed.status_code == 429
    assert failed.json() == {"error": {"code": "llm_quota", "message": LLM_UNAVAILABLE}}
    assert empty.status_code == 422


async def test_streamed_questions_count_against_the_same_limit(db: Database) -> None:
    nitt = Nitt(nitt_of(db, FakeLLM()).deps, NittSettings(nitt_questions_per_minute=1))
    async with client_of(nitt) as client:
        statuses = [
            (await client.post(path, json={"question": "New?"})).status_code
            for path in ("/query", "/query/stream")
        ]
    assert statuses == [200, 429]


async def test_the_regulations_in_force_are_not_crowded_out(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm, rag_top_k=2)
    question = "What attendance must a student have in each course?"
    rules = "/home/academics/rules/"
    for n, year in enumerate((2014, 2015, 2016)):
        text = f"What attendance must a student have in each course? In {year} it was {year}."
        await add_page(nitt, n, f"BTech {year}", text, path=f"{rules}BTech_Regulations_{year}.pdf")
    newest = "Attendance a student must have in each course: 75 percent, by the present rules."
    path = f"{rules}Regulations_B.Tech._2024.pdf"
    await add_page(nitt, 9, "Regulations B.Tech. 2024", newest, path=path)
    llm.push("75 percent [1].")
    reply = await ask(nitt, question)
    assert [s["title"] for s in reply.json()["sources"]] == ["Regulations B.Tech. 2024"]


async def test_regulations_are_left_out_of_other_questions(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm, rag_top_k=1)
    await add_page(nitt, 1, "Library", "Library opening hours are nine to five.")
    path = "/home/academics/rules/Regulations_PG_2024.pdf"
    await add_page(nitt, 2, "Regulations PG 2024", "Attendance of 75 percent is needed.", path=path)
    llm.push("Nine to five [1].")
    await ask(nitt, "What are the library opening hours?")
    [call] = generations(llm)
    assert "Attendance" not in call.messages[1].content


EDITIONS = ("B.Tech._2024", "B.Arch._2025", "B.Sc.%20B.Ed._2024", "PG_2024")
EDITIONS += ("M.S.%20(by%20Research)_2024", "Ph.D._2024")


@pytest.mark.parametrize(
    ("question", "found"),
    [
        ("My attendance in a B.Tech course is 68%", {"B.Tech._2024"}),
        ("btech attendance", {"B.Tech._2024"}),
        ("Honours in B. Tech?", {"B.Tech._2024"}),
        ("attendance for M.Tech students", {"PG_2024"}),
        ("mba and mca grades", {"PG_2024"}),
        ("maximum duration of a PhD", {"Ph.D._2024"}),
        ("M.S. (by Research) thesis", {"M.S.%20(by%20Research)_2024"}),
        ("B.Sc. B.Ed. credits", {"B.Sc.%20B.Ed._2024"}),
        ("B.Arch or B.Tech?", {"B.Arch._2025", "B.Tech._2024"}),
        ("How is the S grade given? Ms. Rao asks", set(EDITIONS)),
    ],
)
async def test_the_regulations_of_the_named_programme(
    db: Database, question: str, found: set[str]
) -> None:
    nitt = nitt_of(db, FakeLLM())
    start = "/home/academics/rules/Regulations_"
    for n, edition in enumerate(EDITIONS):
        await add_page(nitt, n, edition, "Rules.", path=f"{start}{edition}.pdf")
    await add_page(
        nitt, 9, "Old", "Rules.", path="/home/academics/rules/BTech_Regulations_2014.pdf"
    )
    async with db.read() as s:
        titles = await s.scalars(select(SitePage.title).where(regulations_for(question)))
        assert set(titles) == found


@pytest.mark.parametrize(
    ("question", "term"),
    [
        ("I missed a cycle test because of fever", "compensation assessment"),
        ("Is there a retest?", "compensation assessment"),
        ("can i write a re-test", "compensation assessment"),
        ("When is the reassessment?", "supplementary examination"),
        ("I have an arrear in maths", "backlog courses, supplementary examination"),
        ("condonation of attendance", "relaxation of attendance"),
        ("Who is my faculty adviser?", "academic mentor"),
        ("Can I take a gap year?", "temporary break of study"),
    ],
)
def test_old_words_are_searched_in_the_present_ones(question: str, term: str) -> None:
    assert in_present_terms(question) == f"{question} ({term})"


@pytest.mark.parametrize("question", ["library timings?", "Is there a written test for the PhD?"])
def test_other_words_are_left_alone(question: str) -> None:
    assert in_present_terms(question) == question


@pytest.mark.parametrize(
    "question",
    [
        "When do the next exams start?",
        "end sem dates?",
        "When does the institute reopen?",
        "How many days until the first assessment?",
        "last date for late course registration, and when do classes end",
    ],
)
def test_questions_about_dates_want_the_schedule(question: str) -> None:
    assert wants_schedule(question)


@pytest.mark.parametrize(
    "question",
    [
        "How many marks is the first assessment?",
        "When does the library open?",
        "What classes does CSE A have on Monday, and when do they start?",
        "Who is the Dean?",
    ],
)
def test_other_questions_do_not(question: str) -> None:
    assert not wants_schedule(question)


SCHEDULES = (
    "Academic Schedule B.Tech. (II, IV) and B.Arch. (II) January 2027 Session",
    "Academic Schedule B.Tech. (I) and B.Arch. (I) July 2026",
    "Academic Schedule B.Sc. B.Ed. (II) January 2027 Session",
    "Academic Schedule M.Tech., M.Arch., MA (II) and MCA (II) Jan Session 2027",
    "Academic Schedule MBA (V Trimester) October 2026 session",
)
B_TECH, B_TECH_FIRST, B_SC, M_TECH, MBA = SCHEDULES


@pytest.mark.parametrize(
    ("question", "today", "found"),
    [
        ("next exams?", date(2026, 12, 26), {B_TECH, B_TECH_FIRST, M_TECH}),
        ("next exams?", date(2027, 3, 1), {B_TECH, M_TECH}),
        ("next exams?", date(2026, 11, 30), {B_TECH_FIRST}),
        ("btech exams", date(2026, 12, 26), {B_TECH, B_TECH_FIRST}),
        ("B.Sc. B.Ed. exams", date(2026, 12, 26), {B_SC}),
        ("MBA exams", date(2026, 12, 26), {MBA}),
        ("M.Tech and MBA exams", date(2026, 12, 26), {M_TECH, MBA}),
        ("next exams?", date(2027, 9, 1), set()),
    ],
)
async def test_the_schedules_of_the_present_sessions(
    db: Database, question: str, today: date, found: set[str]
) -> None:
    nitt = nitt_of(db, FakeLLM())
    old = "Academic Schedule B.Tech. (II, IV) and B.Arch. (II) January 2025 Session"
    calendar = "Academic Calendar B.Tech. (II, IV) January 2027 Session"
    for n, title in enumerate((*SCHEDULES, old, calendar)):
        await add_page(nitt, n, title, "Dates.")
    async with db.read() as s:
        titles = await s.scalars(select(SitePage.title).where(schedules_for(question, today)))
        assert set(titles) == found


async def test_the_present_schedule_is_not_crowded_out(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm, rag_top_k=1)
    question = "When do the next exams start?"
    await add_page(nitt, 1, "Academic Calendar January 2025", question)
    title = "Academic Schedule B.Tech. (II, IV) January 2027 Session"
    await add_page(nitt, 2, title, "15.02.2027 First Assessment")
    llm.push("15 February 2027 [1].")
    await ask(nitt, question)
    [call] = generations(llm)
    assert "15.02.2027" in call.messages[1].content


async def test_a_chat_is_summed_up_and_the_summary_goes_with_the_next_question(
    db: Database,
) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("An MBA student, asked about fees.", "MBA examination fees", "Friday [1].")
    async with client_of(nitt) as client:
        turns = [{"question": "I am in MBA. Fees?", "answer": "On Friday [1]"}]
        body = {"history": turns, "summary": "Lives in Opal."}
        reply = await client.post("/query/summary", json=body)
        assert reply.json() == {"summary": "An MBA student, asked about fees."}
        asked = {"question": "When are my examination fees due?", **reply.json()}
        assert (await client.post("/query", json=asked)).json()["sources"]
    summed, rewritten, answered = generations(llm)
    assert summed.messages[0].content == PROMPT.summary
    assert "Lives in Opal." in summed.messages[1].content
    assert "Q: I am in MBA. Fees?\nA: On Friday" in summed.messages[1].content
    assert queries(llm, "MBA examination fees")
    for call in (rewritten, answered):
        assert "An MBA student" in call.messages[1].content


@pytest.mark.parametrize("body", [{}, {"history": []}, {"history": "all of it"}])
async def test_there_must_be_something_to_sum_up(db: Database, body: Any) -> None:
    llm = FakeLLM()
    async with client_of(nitt_of(db, llm)) as client:
        assert (await client.post("/query/summary", json=body)).status_code == 422
    assert llm.calls == []


@pytest.mark.parametrize("summary", [None, 7, "\x00", "s" * 100_000])
async def test_an_odd_summary_does_not_fail_the_question(db: Database, summary: Any) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].", "Friday [1].")  # a rewrite may come first
    async with client_of(nitt) as client:
        reply = await client.post("/query", json={"question": QUESTION, "summary": summary})
    assert reply.status_code == 200
    assert len(generations(llm)[-1].messages[1].content) < 3_000


async def test_summaries_are_limited_apart_from_questions_but_count_for_the_day(
    db: Database,
) -> None:
    llm = FakeLLM()
    limits = NittSettings(nitt_questions_per_minute=1, nitt_questions_per_day=2)
    nitt = Nitt(nitt_of(db, llm, cache=Cache()).deps, limits)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].", "A summary.")
    async with client_of(nitt) as client:
        body = {"history": [{"question": "Fees?", "answer": "Friday"}]}
        assert (await client.post("/query", json={"question": QUESTION})).status_code == 200
        assert (await client.post("/query/summary", json=body)).status_code == 200
        assert (await client.post("/query/summary", json=body)).status_code == 429
