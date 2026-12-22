"""The gated client, exercised through the fake: gates, usage, the query cache and pacing."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncGenerator, Sequence

import pytest

from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import LLMBudgetError, LLMDisabledError
from lynxlib.llm import (
    EmbedTask,
    GatedLLM,
    LLMResponse,
    LLMSettings,
    MemoryUsageSink,
    Message,
    Purpose,
    StreamChunk,
    ToolCall,
    ToolSpec,
    Usage,
    UsageRecord,
)
from lynxlib.llm.base import l2_normalize
from lynxlib.llm.fake import FakeExhausted, FakeLLM, hashed_embedding, tool_call

MSG = [Message("user", "hello")]


def _settings(**values: object) -> LLMSettings:
    return LLMSettings(_env_file=None, **values)


class PacerSpy:
    """Stands in for the document pacer and notes what each call cost."""

    def __init__(self, events: list[object]) -> None:
        self.events = events

    async def acquire(self, cost: int = 1) -> None:
        self.events.append(cost)


# --- the fake -------------------------------------------------------------------------------


async def test_fake_replays_records_and_fails_when_empty() -> None:
    fake = FakeLLM(["hello", {"a": 1}, tool_call("search", q="x")])
    assert (await fake.generate(MSG, purpose=Purpose.CHAT)).text == "hello"
    assert (await fake.generate(MSG, purpose=Purpose.REVIEW)).text == '{"a": 1}'
    r = await fake.generate(MSG, purpose=Purpose.CHAT)
    assert r.tool_calls[0].arguments == {"q": "x"}
    assert [c.purpose for c in fake.calls] == [Purpose.CHAT, Purpose.REVIEW, Purpose.CHAT]
    assert len(fake.calls_for(Purpose.CHAT)) == 2
    with pytest.raises(FakeExhausted):
        await fake.generate(MSG, purpose=Purpose.CHAT)


async def test_fake_stream_callable_and_exception() -> None:
    fake = FakeLLM(
        [lambda call: f"echo:{call.messages[-1].content}", RuntimeError("boom")],
        stream_chunk_chars=3,
    )
    chunks = [c async for c in fake.stream(MSG, purpose=Purpose.CHAT)]
    assert "".join(c.delta for c in chunks) == "echo:hello"
    assert chunks[-1].response is not None
    with pytest.raises(RuntimeError):
        await fake.generate(MSG, purpose=Purpose.CHAT)


async def test_fake_disabled_and_usage_records() -> None:
    sink = MemoryUsageSink()
    fake = FakeLLM(["x"], sink=sink)
    await fake.generate(MSG, purpose=Purpose.CHAT)
    assert sink.records[0].purpose is Purpose.CHAT
    assert sink.records[0].ok
    fake.enabled = False
    with pytest.raises(LLMDisabledError):
        await fake.generate(MSG, purpose=Purpose.CHAT)


async def test_fake_embeddings_deterministic_and_similar() -> None:
    fake = FakeLLM()
    a, b, c = await fake.embed(
        ["python backend engineer", "backend python engineer", "pastry chef"], task="document"
    )
    assert a == pytest.approx(b)
    assert sum(x * y for x, y in zip(a, c, strict=True)) < 0.5
    assert hashed_embedding("", 4) == [1.0, 0, 0, 0]


async def test_fake_keeps_the_provider_fields_of_a_tool_call() -> None:
    call = ToolCall("c1", "search", {"q": "x"}, extra={"signature": "abc"})
    fake = FakeLLM([LLMResponse(tool_calls=(call,))] * 2)
    assert (await fake.generate(MSG, purpose=Purpose.AGENT)).tool_calls == (call,)
    chunks = [c async for c in fake.stream(MSG, purpose=Purpose.AGENT)]
    assert chunks[-1].response is not None
    assert chunks[-1].response.tool_calls == (call,)


# --- gates and usage ------------------------------------------------------------------------


async def test_budget_rejects_before_call() -> None:
    sink = MemoryUsageSink()
    fake = FakeLLM(settings=_settings(llm_budget_chat=10), sink=sink)
    long = [Message("user", "x" * 100)]
    with pytest.raises(LLMBudgetError):
        await fake.generate(long, purpose=Purpose.CHAT)
    with pytest.raises(LLMBudgetError):
        await anext(fake.stream(long, purpose=Purpose.CHAT))
    assert fake.calls == []
    assert sink.records == []


async def test_every_embedding_batch_is_checked_before_the_first_call() -> None:
    fake = FakeLLM(settings=_settings(llm_embed_batch=1, llm_budget_embedding=10))
    with pytest.raises(LLMBudgetError):
        await fake.embed(["short", "x" * 100], task="document")
    assert fake.calls == []


async def test_usage_is_recorded_for_answers_and_failures() -> None:
    sink, clock = MemoryUsageSink(), FixedClock()
    fake = FakeLLM(["four", RuntimeError("boom")], sink=sink)
    fake.clock = clock
    await fake.generate(MSG, purpose=Purpose.CHAT)
    with pytest.raises(RuntimeError):
        await fake.generate(MSG, purpose=Purpose.CHAT)
    good, bad = sink.records
    assert (good.ok, good.model, good.output_tokens, good.at) == (True, "fake", 1, clock.now())
    assert good.input_tokens == good.estimated_input_tokens > 0
    assert (bad.ok, bad.model, bad.input_tokens) == (False, "fake", 0)
    assert bad.budget == fake.settings.llm_budget_chat


async def test_a_stream_left_early_still_reports_usage() -> None:
    sink = MemoryUsageSink()
    fake = FakeLLM(["a long answer"], sink=sink, stream_chunk_chars=3)
    stream = fake.stream(MSG, purpose=Purpose.CHAT)
    async for _ in stream:
        break
    await stream.aclose()  # type: ignore[attr-defined]
    (record,) = sink.records
    assert (record.ok, record.input_tokens, record.output_tokens) == (False, 0, 0)


async def test_closing_a_stream_early_closes_the_provider_stream_first() -> None:
    events: list[str] = []

    class Sink(MemoryUsageSink):
        async def record(self, rec: UsageRecord) -> None:
            events.append("usage")

    class Streaming(FakeLLM):
        async def _stream(
            self,
            messages: Sequence[Message],
            *,
            purpose: Purpose,
            tools: Sequence[ToolSpec],
            max_output_tokens: int,
            estimate: int,
        ) -> AsyncGenerator[StreamChunk]:
            try:
                yield StreamChunk(delta="a")
                yield StreamChunk(delta="b")
            finally:
                events.append("closed")

    stream = Streaming(sink=Sink()).stream(MSG, purpose=Purpose.CHAT)
    await anext(stream)
    await stream.aclose()  # type: ignore[attr-defined]
    assert events == ["closed", "usage"]


# --- embeddings -----------------------------------------------------------------------------


async def test_repeated_query_is_embedded_once() -> None:
    sink = MemoryUsageSink()
    llm = FakeLLM(sink=sink)
    a = await llm.embed(["Hostel  Fees"], task="query")
    b = await llm.embed(["hostel fees"], task="query")
    assert a == b and len(llm.calls) == 1
    assert len(sink.records) == 1  # a cache hit is not a provider call
    assert llm.calls[0].messages[0].content == "Hostel  Fees"  # only the key is rewritten
    await llm.embed(["hostel fees"], task="document")
    assert len(llm.calls) == 2


async def test_query_vector_is_cached_normalized_under_model_and_size() -> None:
    cache = Cache(prefix="app")
    settings = _settings(llm_embed_model="m1", llm_embed_dim=8)
    (vec,) = await FakeLLM(settings=settings, cache=cache).embed(["Fees due"], task="query")
    digest = hashlib.sha256(b"fees due").hexdigest()
    assert await cache.get_json(f"app:emb:m1:8:{digest}") == vec
    assert sum(x * x for x in vec) == pytest.approx(1.0)

    same = FakeLLM(settings=settings, cache=cache)
    assert await same.embed(["fees due"], task="query") == [vec]
    assert same.calls == []
    for other in ({"llm_embed_model": "m2", "llm_embed_dim": 8}, {"llm_embed_model": "m1"}):
        llm = FakeLLM(settings=_settings(**other), cache=cache)
        await llm.embed(["fees due"], task="query")
        assert len(llm.calls) == 1


async def test_clients_without_a_cache_do_not_share_one() -> None:
    first, second = FakeLLM(), FakeLLM()
    await first.embed(["fees"], task="query")
    await second.embed(["fees"], task="query")
    assert len(second.calls) == 1


async def test_query_cache_ttl_comes_from_settings() -> None:
    llm = FakeLLM(settings=_settings(llm_query_embed_ttl_s=0))
    await llm.embed(["fees"], task="query")
    await llm.embed(["fees"], task="query")
    assert len(llm.calls) == 2


async def test_a_cached_query_is_refused_when_calls_are_off() -> None:
    llm = FakeLLM()
    await llm.embed(["fees"], task="query")
    llm.enabled = False
    with pytest.raises(LLMDisabledError):
        await llm.embed(["fees"], task="query")


async def test_documents_are_paced_by_count() -> None:
    llm = FakeLLM(settings=_settings(llm_embed_batch=2))
    costs: list[object] = []
    llm.doc_pacer = PacerSpy(costs)
    await llm.embed(["a", "b", "c"], task="document")
    assert costs == [2, 1]


async def test_each_batch_is_paced_just_before_its_call() -> None:
    events: list[object] = []

    class Watched(FakeLLM):
        async def _embed_batch(
            self, texts: list[str], task: EmbedTask
        ) -> tuple[list[list[float]], Usage]:
            events.append(texts)
            return await super()._embed_batch(texts, task)

    llm = Watched(settings=_settings(llm_embed_batch=2, llm_embed_concurrency=1))
    llm.doc_pacer = PacerSpy(events)
    await llm.embed(["a", "b", "c"], task="document")
    assert events == [2, ["a", "b"], 1, ["c"]]


async def test_queries_are_not_paced_as_documents() -> None:
    llm = FakeLLM()
    costs: list[object] = []
    llm.doc_pacer = PacerSpy(costs)
    await llm.embed(["a"], task="query")
    await llm.embed(["b", "c"], task="query")
    assert costs == []


async def test_document_pacer_follows_the_setting() -> None:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    llm = FakeLLM(settings=_settings(llm_embed_docs_per_minute=60, llm_embed_batch=2))
    llm.doc_pacer._sleep, llm.doc_pacer._monotonic = sleep, lambda: 0.0
    await llm.embed(["a", "b", "c"], task="document")
    assert slept == [2.0]  # no burst: the second batch waits out the first one's two documents


async def test_no_texts_means_no_call() -> None:
    llm = FakeLLM()
    empty: Sequence[str] = []
    assert await llm.embed(empty, task="document") == []
    assert llm.calls == []


# --- a failed or abandoned embed --------------------------------------------------------------


class Stuck(FakeLLM):
    """Batch "bad" fails, "good" answers, any other call hangs until it is cancelled."""

    def __init__(self, concurrency: int, **kwargs: object) -> None:
        settings = _settings(llm_embed_batch=1, llm_embed_concurrency=concurrency)
        super().__init__(settings=settings, **kwargs)  # type: ignore[arg-type]
        self.started: list[str] = []
        self.ended: list[str] = []

    async def _embed_batch(
        self, texts: list[str], task: EmbedTask
    ) -> tuple[list[list[float]], Usage]:
        (text,) = texts
        self.started.append(text)
        try:
            await asyncio.sleep(0)
            if text == "bad":
                raise ValueError("no such model")
            if text != "good":
                await asyncio.Event().wait()
            return [[1.0]], Usage(1, 0)
        finally:
            self.ended.append(text)


class SlowSink(MemoryUsageSink):
    async def record(self, rec: UsageRecord) -> None:
        await asyncio.sleep(0.01)
        await super().record(rec)


async def _embed_fails(llm: Stuck, texts: list[str]) -> None:
    before = asyncio.all_tasks()
    async with asyncio.timeout(2):
        with pytest.raises(ValueError, match="no such model"):
            await llm.embed(texts, task="document")
    started = list(llm.started)
    assert sorted(llm.ended) == sorted(started)  # no call is still running
    assert asyncio.all_tasks() <= before  # and no batch is still waiting for a turn
    await asyncio.sleep(0.02)
    assert llm.started == started


@pytest.mark.parametrize("sink_type", [MemoryUsageSink, SlowSink])
async def test_a_failed_batch_stops_the_others(sink_type: type[MemoryUsageSink]) -> None:
    sink = sink_type()
    llm = Stuck(2, sink=sink)
    await _embed_fails(llm, ["bad", "hang", "c", "d"])
    assert llm.started == ["bad", "hang"]
    # Both calls reached the provider; the batches still queued did not.
    assert [r.ok for r in sink.records] == [False, False]


@pytest.mark.parametrize("sink_type", [MemoryUsageSink, SlowSink])
async def test_a_failed_batch_frees_no_slot_for_a_new_call(
    sink_type: type[MemoryUsageSink],
) -> None:
    llm = Stuck(1, sink=sink_type())
    await _embed_fails(llm, ["bad", "c", "d"])
    assert llm.started == ["bad"]


async def test_a_failed_batch_stops_the_others_before_its_record_is_written() -> None:
    class SlowFailures(MemoryUsageSink):
        async def record(self, rec: UsageRecord) -> None:
            if not rec.ok:
                await asyncio.sleep(0.01)
            await super().record(rec)

    llm = Stuck(2, sink=SlowFailures())  # "good" could free a slot while "bad" is recorded
    await _embed_fails(llm, ["bad", "good", "c"])
    assert llm.started == ["bad", "good"]


async def test_a_finished_batch_keeps_its_usage_record_when_another_fails() -> None:
    sink = SlowSink()  # "good" is still writing its record when "bad" fails
    llm = Stuck(2, sink=sink)
    await _embed_fails(llm, ["good", "bad", "c"])
    assert llm.started == ["good", "bad"]
    assert sorted(r.ok for r in sink.records) == [False, True]


async def test_a_batch_cancelled_while_paced_makes_no_call_and_no_record() -> None:
    class Blocking:
        calls = 0

        async def acquire(self, cost: int = 1) -> None:
            self.calls += 1
            if self.calls > 1:
                await asyncio.Event().wait()

    sink = MemoryUsageSink()
    llm = Stuck(2, sink=sink)
    llm.doc_pacer = Blocking()  # type: ignore[assignment]
    await _embed_fails(llm, ["bad", "c"])
    assert llm.started == ["bad"]
    assert len(sink.records) == 1


async def test_cancelling_the_caller_stops_every_batch() -> None:
    sink = SlowSink()
    llm = Stuck(2, sink=sink)
    caller = asyncio.create_task(llm.embed(["a", "b", "c"], task="document"))
    await asyncio.sleep(0.01)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert llm.started == ["a", "b"]
    assert sorted(llm.ended) == ["a", "b"]
    assert [r.ok for r in sink.records] == [False, False]


def test_l2_normalize() -> None:
    assert l2_normalize([3.0, 4.0]) == pytest.approx([0.6, 0.8])
    assert l2_normalize([0.0, 0.0]) == [0.0, 0.0]


def test_the_base_client_is_ready_and_needs_no_setup() -> None:
    llm = GatedLLM(_settings())
    llm.ensure_ready()
    llm.prepare()
