"""LLM building blocks: settings, types, token estimates, pacing, key rotation, usage sinks."""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from lynxlib.core.pacing import RateLimiter
from lynxlib.llm import (
    KeyRing,
    LLMSettings,
    LogUsageSink,
    MemoryUsageSink,
    Message,
    Purpose,
    ToolCall,
    ToolSpec,
    UsageRecord,
)
from lynxlib.llm.budget import estimate_messages, estimate_text

RECORD = UsageRecord(
    purpose=Purpose.AGENT,
    model="m",
    input_tokens=11,
    output_tokens=3,
    estimated_input_tokens=20,
    budget=100,
    ok=True,
    at=datetime(2026, 1, 5, tzinfo=UTC),
)


# --- settings -------------------------------------------------------------------------------


def test_keys_from_env_are_cleaned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEYS", ' k1 , "k2",k1, ,')
    s = LLMSettings(_env_file=None)
    assert s.llm_api_keys == ["k1", "k2"] and "k1" not in repr(s)


def test_embed_keys_are_cleaned_and_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_EMBED_API_KEYS", "'embed-1', embed-2,")
    s = LLMSettings(_env_file=None)
    assert s.llm_embed_api_keys == ["embed-1", "embed-2"]
    assert "embed-1" not in repr(s) and "embed-1" not in str(s)


def test_litellm_style_model_names_are_accepted() -> None:
    s = LLMSettings(_env_file=None, llm_model="gemini/gemini-3.5-flash-lite")
    assert s.llm_model == "gemini-3.5-flash-lite"
    s = LLMSettings(_env_file=None, llm_model="gemini/gemini-3.5-flash-lite")
    assert s.llm_model == "gemini-3.5-flash-lite"


def test_searches_and_documents_share_a_vector_space() -> None:
    LLMSettings(_env_file=None, llm_embed_model="voyage-4", llm_embed_query_model="voyage-4-lite")
    LLMSettings(_env_file=None, llm_embed_model="other", llm_embed_query_model="other")
    with pytest.raises(ValidationError, match="LLM_EMBED_QUERY_MODEL"):
        LLMSettings(_env_file=None, llm_embed_model="voyage-3.5")
    assert LLMSettings(_env_file=None, llm_model="org/model").llm_model == "org/model"


def test_each_purpose_has_its_budget() -> None:
    s = LLMSettings(_env_file=None)
    assert {p.value: s.budget_for(p) for p in Purpose} == {
        "chat": 16_000,
        "embedding": 60_000,
        "agent": 30_000,
        "review": 8_000,
    }
    assert LLMSettings(_env_file=None, llm_budget_agent=5).budget_for(Purpose.AGENT) == 5


def test_blank_temperature_means_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_TEMPERATURE", "")
    assert LLMSettings(_env_file=None).llm_temperature is None
    monkeypatch.setenv("LLM_TEMPERATURE", "0.2")
    assert LLMSettings(_env_file=None).llm_temperature == 0.2


def test_blank_reasoning_effort_stays_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_CHAT_REASONING_EFFORT", "")
    assert LLMSettings(_env_file=None).llm_chat_reasoning_effort == ""


# --- token estimates ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "cpt", "expected"),
    [("", 3.0, 0), ("abc", 3.0, 1), ("abcd", 3.0, 2), ("x" * 300, 3.0, 100)],
)
def test_estimate_text(text: str, cpt: float, expected: int) -> None:
    assert estimate_text(text, cpt) == expected


def test_estimate_messages_counts_tools_and_overhead() -> None:
    msgs = [Message("system", "s" * 30), Message("assistant", "", (ToolCall("1", "f", {"a": 1}),))]
    tools = [ToolSpec("t", "d", {})]
    est = estimate_messages(msgs, 3.0, tools, {"x": 1})
    chars = 30 + 1 + len('{"a": 1}') + 1 + 1 + 2 + len('{"x": 1}')
    assert est == math.ceil(chars / 3.0) + 8
    assert est >= chars / 4  # conservative vs ~4 chars/token


# --- pacing ---------------------------------------------------------------------------------


async def test_rate_limiter_spaces_calls() -> None:
    now = [100.0]
    slept: list[float] = []

    async def sleep(d: float) -> None:
        slept.append(d)
        now[0] += d

    rl = RateLimiter(60, burst=1, monotonic=lambda: now[0], sleep=sleep)
    for _ in range(3):
        await rl.acquire()
    assert slept == [1.0, 1.0]
    await RateLimiter(0).acquire()


async def test_rate_limiter_allows_a_burst_then_spaces_calls() -> None:
    now = [100.0]
    slept: list[float] = []

    async def sleep(d: float) -> None:
        slept.append(d)
        now[0] += d

    rl = RateLimiter(60, burst=3, monotonic=lambda: now[0], sleep=sleep)
    for _ in range(3):
        await rl.acquire()
    assert slept == []
    await rl.acquire()
    await rl.acquire()
    assert slept == [1.0, 1.0]
    now[0] += 60  # after a quiet spell the burst is available again
    slept.clear()
    for _ in range(3):
        await rl.acquire()
    assert slept == []


async def test_rate_limiter_charges_by_cost() -> None:
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    lim = RateLimiter(60, burst=1, monotonic=lambda: 0.0, sleep=sleep)
    await lim.acquire(10)
    await lim.acquire(1)
    assert slept == [10.0]


async def test_rate_limiter_ignores_a_call_that_costs_nothing() -> None:
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    lim = RateLimiter(60, burst=1, monotonic=lambda: 0.0, sleep=sleep)
    await lim.acquire(0)
    await lim.acquire()  # the schedule has not moved, so this one is free
    await lim.acquire(0)  # nothing to wait for, although the schedule is now busy
    await lim.acquire(-5)  # and this must not pull the schedule back
    assert slept == []
    await lim.acquire()
    assert slept == [1.0]


# --- key rotation ---------------------------------------------------------------------------


def test_key_ring_skips_cooling_and_excluded_keys() -> None:
    now = [0.0]
    ring = KeyRing(["a", "b"], 60, monotonic=lambda: now[0], choice=lambda seq: seq[0])
    ring.cool("a")
    assert ring.pick() == "b"
    now[0] = 1
    ring.cool("b")
    assert ring.pick() == "a"  # all cooling: the one free soonest
    assert ring.pick(exclude={"a", "b"}) is None


def test_key_ring_frees_a_key_after_its_cooldown() -> None:
    now = [0.0]
    ring = KeyRing(["a", "b"], 60, monotonic=lambda: now[0], choice=lambda seq: seq[-1])
    ring.cool("b")
    now[0] = 59
    assert ring.pick() == "a"
    now[0] = 60
    assert ring.pick() == "b"


def test_key_ring_ignores_unknown_keys_and_may_be_empty() -> None:
    ring = KeyRing(["a"], 60, monotonic=lambda: 0.0)
    ring.cool("stranger")
    assert len(ring) == 1 and ring.pick() == "a"
    assert ring.pick(exclude={"a"}) is None
    empty = KeyRing([], 60)
    assert len(empty) == 0 and empty.pick() is None


def test_key_ring_does_not_show_its_keys() -> None:
    ring = KeyRing(["s3cret-key"], 60)
    ring.cool("s3cret-key")
    assert "s3cret" not in repr(ring) and "s3cret" not in str(ring)


# --- usage sinks ----------------------------------------------------------------------------


async def test_memory_sink_keeps_records() -> None:
    sink = MemoryUsageSink()
    await sink.record(RECORD)
    assert sink.records == [RECORD]


async def test_log_sink_logs_the_token_counts(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="lynx.llm")
    await LogUsageSink().record(RECORD)
    (line,) = caplog.records
    component, event, fields = line.__dict__["lynx"]
    assert (component, event) == ("llm", "llm.usage")
    assert fields == {
        "purpose": "agent",
        "model": "m",
        "input_tokens": 11,
        "output_tokens": 3,
        "estimated_input_tokens": 20,
        "ok": True,
    }
