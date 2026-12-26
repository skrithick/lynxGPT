"""Cited answers. The model is `FakeLLM`; the passages come from a real corpus, or from
`extra_hits` where a test needs them exactly."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
import test_corpus as vectors

from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import LLMBudgetError, LLMCallError, LLMQuotaError, UsageError
from lynxlib.db import Database
from lynxlib.llm import LLMResponse, MemoryUsageSink, Purpose
from lynxlib.llm.fake import FakeCall, FakeLLM
from lynxlib.retrieval import (
    Answer,
    Answerer,
    AnswerPrompt,
    Citation,
    Corpus,
    Hit,
    RetrievalSettings,
    Turn,
    build_context,
    compact_history,
    group_by_source,
    keep_cited,
    needs_rewrite,
)

app_tables = vectors.app_tables

PROMPT = AnswerPrompt(
    system="Answer from the passages and cite them.",
    rewrite="Rewrite the last question as a standalone query.",
    no_answer="I don't have enough information to answer that.",
)
QUESTION = "What are fees?"


def hit(
    item_id: int,
    text: str = "t",
    *,
    source: str = "articles",
    index: int = 0,
    headings: str = "",
    title: str | None = None,
) -> Hit:
    title = f"T{item_id}" if title is None else title
    url = f"https://x/{item_id}"
    return Hit(source, item_id, index, text, headings, 0.1, title or None, url)


class Bench:
    """An answerer over a real corpus, and everything it talks to."""

    def __init__(
        self,
        db: Database,
        *,
        extra: list[Hit] | None = None,
        cache: Cache | None = None,
        llm: FakeLLM | None = None,
        prompt: AnswerPrompt = PROMPT,
        tz: timezone = UTC,
        retry_empty: bool = False,
        **settings: Any,
    ) -> None:
        self.db = db
        self.llm = llm or vectors.make_llm()
        self.settings = RetrievalSettings(_env_file=None, **settings)
        self.corpus = Corpus(
            db,
            self.llm,
            name="docs",
            sources={"articles": vectors.ARTICLES},
            settings=self.settings,
        )
        self.cache = cache or Cache()
        self.clock = FixedClock()
        self.asked_extra: list[str] = []
        self.extra = extra
        # Run once during the next `ask`, after it has read the version and the day.
        self.meanwhile: Callable[[], Awaitable[None]] | None = None

        async def extra_hits(question: str) -> list[Hit]:
            self.asked_extra.append(question)
            if self.meanwhile:
                once, self.meanwhile = self.meanwhile, None
                await once()
            return list(self.extra or [])

        self.answerer = Answerer(
            self.corpus,
            self.llm,
            self.cache,
            self.clock,
            prompt=prompt,
            settings=self.settings,
            extra_hits=None if extra is None else extra_hits,
            retry_empty=retry_empty,
            tz=tz,
        )

    def calls(self) -> list[FakeCall]:
        return [c for c in self.llm.calls if c.method == "generate"]

    def searched(self) -> list[str]:
        return [c.messages[0].content for c in self.llm.calls if c.method == "embed"]

    def sent(self, call: int = -1) -> str:
        return self.calls()[call].messages[-1].content


# --- citations and context ------------------------------------------------------------------------

SOURCES = [Citation("articles", f"T{i}", f"https://x/{i}") for i in (1, 2, 3, 4)]


def titles(sources: list[Citation]) -> list[str]:
    return [s.title for s in sources]


def test_group_by_source_merges_chunks_in_best_first_order() -> None:
    hits = [hit(1, "a"), hit(1, "b", source="pages"), hit(1, "c", index=1)]
    assert [[h.text for h in g] for g in group_by_source(hits)] == [["a", "c"], ["b"]]


def test_context_is_numbered_by_source() -> None:
    hits = [hit(1, "a"), hit(1, "b", index=1), hit(2, "c")]
    assert build_context(group_by_source(hits)) == "[1] a\nb\n\n[2] c"


def test_title_is_sent_once_per_source() -> None:
    group = [
        hit(1, "T\nFees\na", title="T", headings="Fees"),
        hit(1, "T\nFees\nb", title="T", headings="Fees", index=1),
        hit(1, "T\nDates\nc", title="T", headings="Dates", index=2),
    ]
    assert build_context([group]) == "[1] T\nFees\na\nb\nDates\nc"


def test_each_source_keeps_its_own_title() -> None:
    hits = [hit(1, "T\nFees\na", headings="Fees"), hit(2, "T\nFees\nb", headings="Fees")]
    assert build_context(group_by_source(hits)) == "[1] T\nFees\na\n\n[2] T\nFees\nb"


def test_only_whole_leading_lines_are_dropped() -> None:
    group = [
        hit(1, "T\nFees\na", title="T", headings="Fees"),
        # A longer first line, then a body that repeats the title and the heading.
        hit(1, "T and more\nb", title="T", index=1),
        hit(1, "T\nFees\nT\nFees", title="T", headings="Fees", index=2),
    ]
    assert build_context([group]) == "[1] T\nFees\na\nT and more\nb\nFees\nT\nFees"


def test_without_a_title_the_heading_is_dropped_once() -> None:
    group = [
        hit(1, "Fees\na", title="", headings="Fees"),
        hit(1, "Fees\nFees\nb", title="", headings="Fees", index=1),
    ]
    assert build_context([group]) == "[1] Fees\na\nFees\nb"


def test_body_text_that_two_chunks_open_with_is_kept() -> None:
    group = [hit(1, "Yes\na", title=""), hit(1, "Yes\nb", title="", index=1)]
    assert build_context([group]) == "[1] Yes\na\nYes\nb"
    titled = [hit(1, "Yes\na", title="T"), hit(1, "Yes\nb", title="T", index=1)]
    assert build_context([titled]) == "[1] Yes\na\nYes\nb"


def test_a_title_is_recognised_as_it_was_stored() -> None:
    title = " Exam\n  dates "
    group = [hit(1, "Exam dates\na", title=title), hit(1, "Exam dates\nb", title=title, index=1)]
    assert build_context([group]) == "[1] Exam dates\na\nb"


def test_a_prefixed_title_is_sent_once() -> None:
    top = "Circular, issued 07 May 2026: Fee details"
    group = [
        hit(1, f"{top}\nFees\na", title="Fee details", headings="Fees"),
        hit(1, f"{top}\nFees\nb", title="Fee details", headings="Fees", index=1),
        hit(1, f"{top}\nDates\nc", title="Fee details", headings="Dates", index=2),
    ]
    assert build_context([group]) == f"[1] {top}\nFees\na\nb\nDates\nc"


def test_without_a_title_a_heading_returned_to_is_kept() -> None:
    group = [
        hit(1, "A\na", title="", headings="A"),
        hit(1, "B\nb", title="", headings="B", index=1),
        hit(1, "A\nc", title="", headings="A", index=2),
    ]
    assert build_context([group]) == "[1] A\na\nB\nb\nA\nc"


def test_a_passage_with_nothing_left_is_left_out() -> None:
    group = [
        hit(1, "T\nFees", title="T"),
        hit(1, "T", title="T", index=1),
        hit(1, "T\nb", title="T", index=2),
    ]
    assert build_context([group]) == "[1] T\nFees\nb"


def test_only_cited_sources_are_kept_and_renumbered() -> None:
    answer, sources = keep_cited("Fees are due **Friday** [3]. Pay online [1][3].", SOURCES)
    assert answer == "Fees are due **Friday** [1]. Pay online [2][1]."
    assert titles(sources) == ["T3", "T1"]  # T2 and T4 were context only


def test_grouped_citations_are_split_and_deduplicated() -> None:
    answer, sources = keep_cited("See [4, 2, 4].", SOURCES)
    assert answer == "See [1][2]."
    assert titles(sources) == ["T4", "T2"]


def test_a_group_with_an_unknown_number_keeps_only_the_known_ones() -> None:
    answer, sources = keep_cited("x [2]. y [1, 9].", SOURCES[:2])
    assert answer == "x [1]. y [2]."
    assert titles(sources) == ["T2", "T1"]


def test_a_group_with_no_known_number_is_left_as_written() -> None:
    answer, sources = keep_cited("In [2024, 2025] see [9] and [2].", SOURCES)
    assert answer == "In [2024, 2025] see [9] and [1]."
    assert titles(sources) == ["T2"]


def test_links_and_non_source_numbers_are_left_alone() -> None:
    text = "Batch [2024] rules, see [the portal](http://x) and [3](http://y) [2]."
    answer, sources = keep_cited(text, SOURCES)
    assert answer == "Batch [2024] rules, see [the portal](http://x) and [3](http://y) [1]."
    assert titles(sources) == ["T2"]


def test_uncited_answer_has_no_sources() -> None:
    assert keep_cited("The passages don't say.", SOURCES) == ("The passages don't say.", [])


# --- history --------------------------------------------------------------------------------------


def test_history_is_compacted_to_recent_short_turns() -> None:
    turns = [Turn(f"q{i}\n now", "word " * 200 + "[1][2]") for i in range(5)]
    text = compact_history(turns)
    assert text.startswith("Q: q2 now\nA: word")
    assert "q1" not in text  # only the last 3 turns
    answers = [line for line in text.splitlines() if line.startswith("A: ")]
    assert len(answers) == 3
    assert all(len(a) <= 300 + 4 and a.endswith("word…") for a in answers)
    assert "[1]" not in text
    assert compact_history([]) == ""


@pytest.mark.parametrize(
    "question",
    [
        "How do I register for them?",
        "Is it open on public holidays?",
        "and for PG?",
        "Saturday?",
        "What about the hostel fees?",
        "Which one is newer?",
    ],
)
def test_dependent_follow_ups_are_rewritten(question: str) -> None:
    assert needs_rewrite(question)


@pytest.mark.parametrize(
    "question",
    [
        "What documents do I need for NSP scholarship verification?",
        "When are the MBA supplementary exams?",
    ],
)
def test_standalone_questions_are_not_rewritten(question: str) -> None:
    assert not needs_rewrite(question)


# --- answering ------------------------------------------------------------------------------------


async def test_answer_cites_what_was_found(db: Database, app_tables: None) -> None:
    bench = Bench(db)
    await vectors.add(db, vectors.article(1, "Fees"), vectors.row(1, "fees due friday"))
    bench.llm.push("Friday [1].")
    result = await bench.answerer.ask("fees due?")
    assert result == Answer("Friday [1].", (Citation("articles", "Fees", "https://x/a/1"),))
    [call] = bench.calls()
    assert call.purpose is Purpose.CHAT
    assert call.temperature == bench.settings.rag_temperature
    assert call.max_output_tokens == bench.settings.rag_max_output_tokens
    assert call.messages[0].content == PROMPT.system
    assert bench.sent() == (
        "Today is 05 January 2026.\n\nContext:\n[1] fees due friday\n\nQuestion: fees due?"
    )


async def test_search_cutoff_and_top_k_apply(db: Database, app_tables: None) -> None:
    bench = Bench(db, rag_top_k=2, rag_max_distance=0.5)
    await vectors.add(db, *(vectors.article(i) for i in (1, 2, 3)))
    await vectors.add(
        db,
        vectors.row(1, "alpha beta"),
        vectors.row(2, "alpha beta gamma"),
        vectors.row(3, "quite unrelated words"),
    )
    bench.llm.push("x [1]", "y [1]")
    await bench.answerer.ask("alpha beta")
    assert "[1] alpha beta\n\n[2] alpha beta gamma\n\nQuestion" in bench.sent()
    await bench.answerer.ask("unrelated words quite")
    assert "[1] quite unrelated words\n\nQuestion" in bench.sent()


async def test_an_untitled_item_is_cited_as_unknown(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1, title="")])
    bench.llm.push("a [1]")
    result = await bench.answerer.ask(QUESTION)
    assert result.sources == (Citation("articles", "Unknown", "https://x/1"),)


async def test_nothing_found_makes_no_generate_call(db: Database, app_tables: None) -> None:
    bench = Bench(db)
    expected = Answer(PROMPT.no_answer, ())
    assert await bench.answerer.ask(QUESTION) == expected
    assert bench.calls() == []
    # Not cached: once something is there, it is found even at the same version.
    await vectors.add(db, vectors.article(1), vectors.row(1, "what are fees"))
    bench.llm.push("a [1]")
    assert (await bench.answerer.ask(QUESTION)).text == "a [1]"


@pytest.mark.parametrize("question", ["", "  \n "])
async def test_an_empty_question_is_a_usage_error(db: Database, question: str) -> None:
    bench = Bench(db, extra=[hit(1)])
    with pytest.raises(UsageError, match="question"):
        await bench.answerer.ask(question)
    assert bench.llm.calls == []
    assert bench.asked_extra == []


async def test_follow_up_is_rewritten_before_retrieval(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push("How to register for\nMBA supplementary exams ", "Register on MIS [1]")
    history = [Turn("When are the MBA supplementary exams?", "23-27 November [1]")]
    result = await bench.answerer.ask("How do I register for them?", history)
    assert result.text == "Register on MIS [1]"
    assert bench.searched() == ["How to register for MBA supplementary exams"]
    assert bench.asked_extra == ["How do I register for them?"]
    rewrite, _ = bench.calls()
    assert rewrite.purpose is Purpose.CHAT
    assert (rewrite.temperature, rewrite.max_output_tokens) == (0, 60)
    earlier = "Q: When are the MBA supplementary exams?\nA: 23-27 November"
    assert [m.content for m in rewrite.messages] == [
        PROMPT.rewrite,
        f"{earlier}\n\nLast question: How do I register for them?",
    ]
    assert f"Earlier in this conversation:\n{earlier}\n\nContext:" in bench.sent()
    assert "Question: How do I register for them?" in bench.sent()


async def test_first_question_makes_no_rewrite_call(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push("a [1]")
    await bench.answerer.ask("and for them?")
    assert len(bench.calls()) == 1
    assert bench.searched() == ["and for them?"]


@pytest.mark.parametrize(
    "reply", [LLMQuotaError("quota"), "  ", LLMResponse(text="fees of", finish_reason="length")]
)
async def test_failed_rewrite_falls_back_to_the_question(
    db: Database, app_tables: None, reply: Any
) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push(reply, "a [1]")
    result = await bench.answerer.ask("and for PG?", [Turn("fees for UG?", "100")])
    assert result.text == "a [1]"
    assert bench.searched() == ["and for PG?"]


@pytest.mark.parametrize(
    "reply", [LLMQuotaError("quota"), "  ", LLMResponse(text="fees of", finish_reason="length")]
)
async def test_an_answer_after_a_failed_rewrite_is_not_cached(
    db: Database, app_tables: None, reply: Any
) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push(reply, "weak [1]", "fees of PG", "better [1]")
    history = [Turn("fees for UG?", "100")]
    assert (await bench.answerer.ask("and for PG?", history)).text == "weak [1]"
    assert (await bench.answerer.ask("and for PG?", history)).text == "better [1]"
    made = len(bench.llm.calls)
    assert (await bench.answerer.ask("and for PG?", history)).text == "better [1]"
    assert len(bench.llm.calls) == made


async def test_a_failed_extra_search_reaches_the_caller(db: Database) -> None:
    async def fail(question: str) -> list[Hit]:
        raise LLMQuotaError("quota")

    bench = Bench(db)
    answerer = Answerer(
        bench.corpus,
        bench.llm,
        bench.cache,
        bench.clock,
        prompt=PROMPT,
        settings=bench.settings,
        extra_hits=fail,
    )
    with pytest.raises(LLMQuotaError):
        await answerer.ask(QUESTION)
    assert bench.calls() == []


async def test_extra_hits_are_not_repeated(db: Database, app_tables: None) -> None:
    newest = [hit(2, "newest"), hit(1, "what are fees")]
    bench = Bench(db, extra=newest)
    await vectors.add(db, vectors.article(1), vectors.row(1, "what are fees"))
    await vectors.add(db, vectors.row(1, "fees more", index=1))
    bench.llm.push("a [2]")
    result = await bench.answerer.ask(QUESTION)
    assert "[1] newest\n\n[2] what are fees\nfees more\n\nQuestion" in bench.sent()
    assert titles(list(result.sources)) == ["T1"]


async def test_extra_hits_at_once_come_first_all_the_same(db: Database, app_tables: None) -> None:
    bench = Bench(db)
    await vectors.add(db, vectors.article(1), vectors.row(1, "what are fees"))

    async def extra(question: str) -> list[Hit]:
        return [hit(2, "newest")]

    answerer = Answerer(
        bench.corpus,
        bench.llm,
        bench.cache,
        bench.clock,
        prompt=PROMPT,
        settings=bench.settings,
        extra_hits=extra,
        extra_hits_at_once=True,
    )
    bench.llm.push("a [2]")
    await answerer.ask(QUESTION)
    assert "[1] newest\n\n[2] what are fees" in bench.sent()


async def test_a_citation_of_an_unknown_passage_lists_no_source(
    db: Database, app_tables: None
) -> None:
    bench = Bench(db, extra=[hit(1), hit(2)])
    bench.llm.push("See [9].")
    assert await bench.answerer.ask(QUESTION) == Answer("See [9].", ())


# --- the cache ------------------------------------------------------------------------------------


async def test_same_question_is_answered_once(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1), hit(2)])
    bench.llm.push("a [2]")
    first = await bench.answerer.ask(QUESTION)
    made = len(bench.llm.calls)
    for question in (QUESTION, "  WHAT are\n fees? "):
        assert await bench.answerer.ask(question) == first
    assert len(bench.llm.calls) == made
    assert len(bench.asked_extra) == 1


async def test_a_cached_follow_up_needs_no_rewrite(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push("fees of PG", "a [1]")
    history = [Turn("fees for UG?", "100")]
    first = await bench.answerer.ask("and for PG?", history)
    made = len(bench.llm.calls)
    assert await bench.answerer.ask("and for PG?", history) == first
    assert len(bench.llm.calls) == made


@pytest.mark.parametrize("change", ["content", "day", "history", "question"])
async def test_new_content_day_or_history_misses_the_cache(
    db: Database, app_tables: None, change: str
) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push("old [1]", "new [1]")
    # Long and self-contained, so no rewrite call takes a scripted reply.
    question, history = "What are the hostel fees now?", [Turn("hello", "hi")]
    assert (await bench.answerer.ask(question, history)).text == "old [1]"
    match change:
        case "content":
            async with db.session() as s, s.begin():
                await bench.corpus.replace(s, "articles", 1, [])
        case "day":
            bench.clock.advance(days=1)
        case "history":
            history = [Turn("hello", "good day")]
        case "question":
            question = "What are the hostel dues now?"
    assert (await bench.answerer.ask(question, history)).text == "new [1]"


async def test_another_prompt_or_model_misses_a_shared_cache(
    db: Database, app_tables: None
) -> None:
    cache = Cache()
    other_prompt = AnswerPrompt("Be brief.", PROMPT.rewrite, PROMPT.no_answer)
    other_embed = vectors.make_llm(llm_embed_model="other", llm_embed_query_model="other")
    other_chat = vectors.make_llm()
    other_chat.model_name = "another"
    benches = [
        Bench(db, extra=[hit(1)], cache=cache),
        Bench(db, extra=[hit(1)], cache=cache, prompt=other_prompt),
        Bench(db, extra=[hit(1)], cache=cache, llm=other_embed),
        Bench(db, extra=[hit(1)], cache=cache, llm=other_chat),
    ]
    for i, bench in enumerate(benches):
        bench.llm.push(f"{i} [1]")
        assert (await bench.answerer.ask(QUESTION)).text == f"{i} [1]"


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("rag_top_k", 3),
        ("rag_max_distance", 0.5),
        ("rag_temperature", 0.9),
        ("rag_max_output_tokens", 200),
    ],
)
async def test_another_retrieval_setting_misses_a_shared_cache(
    db: Database, app_tables: None, setting: str, value: float
) -> None:
    cache = Cache()
    before = Bench(db, extra=[hit(1)], cache=cache)
    after = Bench(db, extra=[hit(1)], cache=cache, **{setting: value})
    before.llm.push("old [1]")
    after.llm.push("new [1]")
    assert (await before.answerer.ask(QUESTION)).text == "old [1]"
    assert (await after.answerer.ask(QUESTION)).text == "new [1]"


async def test_content_changed_while_answering_is_not_served_as_new(
    db: Database, app_tables: None
) -> None:
    bench = Bench(db, extra=[hit(1)])

    async def change() -> None:
        async with db.session() as s, s.begin():
            await bench.corpus.replace(s, "articles", 1, [])

    bench.meanwhile = change
    bench.llm.push("old [1]", "new [1]")
    assert (await bench.answerer.ask(QUESTION)).text == "old [1]"
    assert (await bench.answerer.ask(QUESTION)).text == "new [1]"


async def test_the_day_follows_the_time_zone(db: Database, app_tables: None) -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    cache = Cache()
    utc = Bench(db, extra=[hit(1)], cache=cache)
    local = Bench(db, extra=[hit(1)], cache=cache, tz=ist)
    evening = datetime(2026, 1, 5, 20, 0, tzinfo=UTC)
    utc.clock.set(evening)
    local.clock.set(evening)
    utc.llm.push("fifth [1]")
    local.llm.push("sixth [1]")
    assert (await utc.answerer.ask(QUESTION)).text == "fifth [1]"
    assert (await local.answerer.ask(QUESTION)).text == "sixth [1]"
    assert utc.sent().startswith("Today is 05 January 2026.")
    assert local.sent().startswith("Today is 06 January 2026.")
    # Later the same local day, another UTC day.
    local.clock.set(datetime(2026, 1, 6, 10, 0, tzinfo=UTC))
    assert (await local.answerer.ask(QUESTION)).text == "sixth [1]"


async def test_midnight_during_an_ask_leaves_prompt_and_key_on_one_day(
    db: Database, app_tables: None
) -> None:
    bench = Bench(db, extra=[hit(1)])
    before_midnight = datetime(2026, 1, 5, 23, 59, tzinfo=UTC)
    bench.clock.set(before_midnight)

    async def pass_midnight() -> None:
        bench.clock.advance(minutes=2)

    bench.meanwhile = pass_midnight
    bench.llm.push("fifth [1]", "sixth [1]")
    assert (await bench.answerer.ask(QUESTION)).text == "fifth [1]"
    assert bench.sent().startswith("Today is 05 January 2026.")
    assert (await bench.answerer.ask(QUESTION)).text == "sixth [1]"
    bench.clock.set(before_midnight)
    assert (await bench.answerer.ask(QUESTION)).text == "fifth [1]"


@pytest.mark.parametrize(
    "reply",
    [
        "The passages don't say.",
        LLMResponse(text="cut [1]", finish_reason="length"),
        LLMResponse(text="stopped [1]", finish_reason="content_filter"),
        "x [1]. y [9].",
        "x [2]. y [1, 9].",
        "x [1], rules of [2024].",
    ],
)
async def test_weak_answers_are_not_cached(
    db: Database, app_tables: None, reply: str | LLMResponse
) -> None:
    bench = Bench(db, extra=[hit(1), hit(2)])
    bench.llm.push(reply, "full [1]")
    await bench.answerer.ask(QUESTION)
    assert (await bench.answerer.ask(QUESTION)).text == "full [1]"


async def test_an_answer_with_no_finish_reason_is_cached(db: Database, app_tables: None) -> None:
    class Silent(FakeLLM):
        async def _generate(self, *args: Any, **kwargs: Any) -> LLMResponse:
            return replace(await super()._generate(*args, **kwargs), finish_reason="")

    bench = Bench(db, extra=[hit(1)], llm=Silent(["a [1]"]))
    first = await bench.answerer.ask(QUESTION)
    assert await bench.answerer.ask(QUESTION) == first


@pytest.mark.parametrize(
    "stored",
    [
        "text",
        [],
        {"text": "a"},
        {"text": 1, "sources": []},
        {"text": "a", "sources": "x"},
        {"text": "a", "sources": [{"source": "s", "title": "t"}]},
        {"text": "a", "sources": [{"source": "s", "title": "t", "url": 1}]},
    ],
)
async def test_a_malformed_cache_entry_is_a_miss(
    db: Database, app_tables: None, stored: object
) -> None:
    class Broken(Cache):
        async def get_json(self, key: str) -> Any:
            return stored

    bench = Bench(db, extra=[hit(1)], cache=Broken())
    bench.llm.push("a [1]")
    assert (await bench.answerer.ask(QUESTION)).text == "a [1]"


async def test_answers_are_kept_for_the_configured_time(db: Database, app_tables: None) -> None:
    now = [0.0]
    bench = Bench(db, extra=[hit(1)], cache=Cache(monotonic=lambda: now[0]), answer_cache_ttl_s=60)
    bench.llm.push("old [1]", "new [1]")
    await bench.answerer.ask(QUESTION)
    now[0] = 59
    assert (await bench.answerer.ask(QUESTION)).text == "old [1]"
    now[0] = 61
    assert (await bench.answerer.ask(QUESTION)).text == "new [1]"


# --- limits ---------------------------------------------------------------------------------------


def small_budget() -> FakeLLM:
    return vectors.make_llm(llm_budget_chat=500)


def long_hit(item_id: int) -> Hit:
    return hit(item_id, f"{item_id} " + "a" * 600)  # about 200 tokens


async def test_the_lowest_ranked_hits_are_dropped_to_fit_the_budget(
    db: Database, app_tables: None, caplog: pytest.LogCaptureFixture
) -> None:
    bench = Bench(db, extra=[long_hit(i) for i in (1, 2, 3, 4)], llm=small_budget())
    bench.llm.push("b [3]. a [2].")
    result = await bench.answerer.ask(QUESTION)
    assert "[2] 2 a" in bench.sent()
    assert "[3]" not in bench.sent()
    # Passage 3 was not in the prompt that was answered.
    assert result.text == "b [3]. a [1]."
    assert titles(list(result.sources)) == ["T2"]
    [dropped] = [r for r in caplog.records if "do not fit" in r.getMessage()]
    assert "2" in str(dropped.__dict__)


async def test_one_hit_over_the_budget_is_an_error(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1, "a" * 6000), hit(2)], llm=small_budget())
    with pytest.raises(LLMBudgetError):
        await bench.answerer.ask(QUESTION)
    assert bench.calls() == []


async def test_search_uses_the_answerers_own_limits(db: Database, app_tables: None) -> None:
    bench = Bench(db)  # the corpus keeps the defaults
    await vectors.add(db, vectors.article(1), vectors.article(2), vectors.article(3))
    await vectors.add(
        db,
        vectors.row(1, "alpha beta"),
        vectors.row(2, "alpha beta gamma"),
        vectors.row(3, "quite unrelated words"),
    )
    for limits, expected in (
        ({"rag_top_k": 1}, "[1] alpha beta\n\nQuestion"),
        ({"rag_max_distance": 2.0}, "[3] quite unrelated words\n\nQuestion"),
    ):
        answerer = Answerer(
            bench.corpus,
            bench.llm,
            Cache(),
            bench.clock,
            prompt=PROMPT,
            settings=RetrievalSettings(_env_file=None, **limits),
        )
        bench.llm.push("a [1]")
        await answerer.ask("alpha beta")
        assert expected in bench.sent()


@pytest.mark.parametrize("reply", ["", " \n "])
async def test_an_empty_reply_is_an_error(db: Database, app_tables: None, reply: str) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push(reply, "a [1]")
    with pytest.raises(LLMCallError, match="empty"):
        await bench.answerer.ask(QUESTION)
    assert (await bench.answerer.ask(QUESTION)).text == "a [1]"


async def test_extra_hits_can_be_given_the_query_instead_of_the_question(
    db: Database, app_tables: None
) -> None:
    bench = Bench(db)
    given: list[str] = []

    async def extra(text: str) -> list[Hit]:
        given.append(text)
        return [hit(1, "passage")]

    answerer = Answerer(
        bench.corpus,
        bench.llm,
        bench.cache,
        bench.clock,
        prompt=PROMPT,
        settings=bench.settings,
        extra_hits=extra,
        extra_hits_take_query=True,
    )
    bench.llm.push("The fees of the hostel", "Friday [1].")
    await answerer.ask("and that?", [Turn("Who runs the hostel?", "The warden.")])
    assert given == ["The fees of the hostel"]


# --- timings --------------------------------------------------------------------------------------


def timings(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The fields of each timing line, in order."""
    found = [r.lynx for r in caplog.records if hasattr(r, "lynx")]
    return [fields for _, event, fields in found if event == "retrieval.timing"]


async def test_each_step_of_an_answer_is_timed(
    db: Database, app_tables: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="lynx")
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push("fees of PG", "a [1]")
    history = [Turn("Who runs it?", "The dean.")]
    await bench.answerer.ask("and that?", history)
    await bench.answerer.ask("and that?", history)
    answered, cached = timings(caplog)
    assert answered["outcome"] == "answered"
    steps = {"cache_ms", "rewrite_ms", "extra_ms", "embed_ms", "search_ms", "model_ms"}
    assert set(answered) == {"outcome", "corpus", "total_ms", *steps}
    assert all(answered[step] >= 0 for step in steps)
    assert answered["total_ms"] >= max(answered[step] for step in steps)
    assert cached["outcome"] == "cached"
    assert set(cached) == {"outcome", "corpus", "cache_ms", "total_ms"}


async def test_a_question_with_nothing_found_or_that_fails_is_timed_too(
    db: Database, app_tables: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="lynx")
    await Bench(db).answerer.ask(QUESTION)
    broken = Bench(db, extra=[hit(1)])
    broken.llm.push(LLMQuotaError("used up"))
    with pytest.raises(LLMQuotaError):
        await broken.answerer.ask(QUESTION)
    nothing, failed = timings(caplog)
    assert nothing["outcome"] == "nothing_found"
    assert "model_ms" not in nothing
    assert failed["outcome"] == "failed"
    assert "model_ms" in failed
    assert QUESTION not in caplog.text


# --- streaming ------------------------------------------------------------------------------


async def streamed(bench: Bench, question: str = QUESTION) -> tuple[str, Answer]:
    """The pieces joined, and the answer, which has to come last."""
    *pieces, last = [part async for part in bench.answerer.stream(question)]
    assert isinstance(last, Answer)
    assert all(isinstance(piece, str) and piece for piece in pieces)
    return "".join(str(piece) for piece in pieces), last


async def test_a_stream_ends_in_the_answer_that_ask_gives(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1), hit(2)])
    bench.llm.push("Fees are due on Friday [2].", "Fees are due on Friday [2].")
    text, answer = await streamed(bench)
    assert text == "Fees are due on Friday [2]."  # as the model numbered it
    assert answer == Answer(
        "Fees are due on Friday [1].", (Citation("articles", "T2", "https://x/2"),)
    )
    assert await Bench(db, extra=[hit(1), hit(2)], llm=bench.llm).answerer.ask(QUESTION) == answer
    streaming, asking = [c for c in bench.llm.calls if c.method in ("stream", "generate")]
    assert streaming.messages == asking.messages
    assert (streaming.temperature, streaming.max_output_tokens) == (
        asking.temperature,
        asking.max_output_tokens,
    )


async def test_a_streamed_answer_is_cached_for_both_ways_of_asking(
    db: Database, app_tables: None
) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push("On Friday [1].")
    _, answer = await streamed(bench)
    assert await bench.answerer.ask(QUESTION) == answer
    assert await streamed(bench) == ("", answer)


async def test_a_stream_without_passages_calls_no_model(db: Database, app_tables: None) -> None:
    bench = Bench(db)
    assert await streamed(bench) == ("", Answer(PROMPT.no_answer, ()))
    with pytest.raises(UsageError):
        await anext(bench.answerer.stream("  "))


async def test_a_stream_leaves_out_passages_over_the_budget(db: Database, app_tables: None) -> None:
    asking, streaming = Bench(db, extra=[]), Bench(db, extra=[])
    for bench in (asking, streaming):
        bench.extra = [hit(1, "a " * 400), hit(2, "b " * 400)]
        bench.llm.settings = bench.llm.settings.model_copy(update={"llm_budget_chat": 450})
        bench.llm.push("Yes [1].")
    answer = await asking.answerer.ask(QUESTION)
    assert await streamed(streaming) == ("Yes [1].", answer)
    assert "b b" not in streaming.llm.calls[-1].messages[1].content


async def test_a_stream_left_early_is_closed_and_not_cached(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1)])
    sink = bench.llm.sink = MemoryUsageSink()
    bench.llm.push("A long answer about fees [1].")
    stream = bench.answerer.stream(QUESTION)
    assert isinstance(await anext(stream), str)
    await stream.aclose()
    assert sink.records[-1].ok is False
    bench.llm.push("Another [1].")
    assert (await bench.answerer.ask(QUESTION)).text == "Another [1]."


async def test_an_empty_stream_is_an_error(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1)])
    bench.llm.push(" ")
    with pytest.raises(LLMCallError):
        await streamed(bench)


async def test_an_empty_reply_can_be_asked_for_once_more(db: Database, app_tables: None) -> None:
    bench = Bench(db, extra=[hit(1)], retry_empty=True, answer_cache_ttl_s=0)
    bench.llm.push(" ", "a [1]")
    assert (await bench.answerer.ask(QUESTION)).text == "a [1]"
    bench.llm.push("", "b [1]")
    assert (await streamed(bench))[1].text == "b [1]"
    bench.llm.push("", "")
    with pytest.raises(LLMCallError, match="empty"):
        await bench.answerer.ask(QUESTION)


# --- longer conversations -------------------------------------------------------------------------


def remembering(bench: Bench) -> Answerer:
    """An answerer that reads more of a conversation, and can sum it up."""

    async def extra_hits(_question: str) -> list[Hit]:
        return [hit(1)]

    return Answerer(
        bench.corpus,
        bench.llm,
        bench.cache,
        bench.clock,
        prompt=replace(PROMPT, summary="Sum up."),
        settings=bench.settings,
        extra_hits=extra_hits,
        history_turns=5,
        history_answer_chars=20,
        personal=True,
    )


def test_a_summary_comes_before_the_turns() -> None:
    turns = [Turn("q1", "a1"), Turn("q2", "a2")]
    text = compact_history(turns, turns=1, summary="Asks for\nthe north office.")
    assert text == "Summary of what came before: Asks for the north office.\nQ: q2\nA: a2"
    assert compact_history([], summary=" ") == ""


def test_only_with_personal_is_a_question_about_oneself_a_follow_up() -> None:
    question = "When exactly are my fees due?"
    assert not needs_rewrite(question)
    assert needs_rewrite(question, personal=True)
    assert not needs_rewrite("When exactly are hostel fees due?", personal=True)


async def test_the_summary_is_read_with_the_question(db: Database, app_tables: None) -> None:
    bench = Bench(db)
    answerer = remembering(bench)
    bench.llm.push("fees of the north office", "a [1]", "fees of the south office", "b [1]")
    question = "When exactly are my fees due?"
    first = await answerer.ask(question, summary="Of the north office.")
    assert "Of the north office." in bench.sent(0) and "Of the north office." in bench.sent(1)
    second = await answerer.ask(question, summary="Of the south office.")
    assert first != second  # not taken from the cache


@pytest.mark.parametrize(
    ("said", "summary", "rewritten"),
    [
        ("I am of the north office. Fees?", "", True),
        ("What are the office hours?", "Of the north office.", True),
        ("What are the office hours?", "", False),
    ],
)
async def test_what_someone_said_of_themselves_counts_for_any_later_question(
    db: Database, app_tables: None, said: str, summary: str, rewritten: bool
) -> None:
    bench = Bench(db)
    bench.llm.push(*(["fees of the north office"] if rewritten else []), "a [1]")
    question = "When exactly are hostel fees due?"
    await remembering(bench).ask(question, [Turn(said, "Yes.")], summary=summary)
    assert bench.searched() == ["fees of the north office" if rewritten else question]


async def test_summing_up(db: Database, app_tables: None) -> None:
    bench = Bench(db)
    answerer = remembering(bench)
    turns = [Turn(f"q{n}", "word " * 50) for n in range(7)]
    bench.llm.push("Asked  seven\nthings.")
    assert await answerer.summarize(turns, summary="Of the north office.") == "Asked seven things."
    [call] = bench.calls()
    assert call.messages[0].content == "Sum up."
    assert call.messages[1].content.startswith(
        "Summary of what came before: Of the north office.\nQ: q0\nA: word word word word…"
    )
    assert "Q: q6" in call.messages[1].content
    assert await answerer.summarize([], summary="as it was") == "as it was"


@pytest.mark.parametrize("reply", ["  ", LLMResponse(text="Asked", finish_reason="length")])
async def test_half_a_summary_is_an_error(db: Database, app_tables: None, reply: Any) -> None:
    bench = Bench(db)
    bench.llm.push(reply)
    with pytest.raises(LLMCallError):
        await remembering(bench).summarize([Turn("q", "a")])


async def test_a_prompt_must_say_how_to_sum_up(db: Database, app_tables: None) -> None:
    with pytest.raises(UsageError):
        await Bench(db).answerer.summarize([Turn("q", "a")])
