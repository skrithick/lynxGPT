"""Stored chats, the tool-calling assistant, and searching and picking."""

from __future__ import annotations

import asyncio
import gc
import json
import subprocess
import sys
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from example import SEARCH, Listing
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine
from test_search import add_listing, add_site
from trigram import ensure_trigram

from lynxlib.accounts.models import User
from lynxlib.cache import Cache
from lynxlib.chat import assistant as assistant_module
from lynxlib.chat import store
from lynxlib.chat.assistant import APOLOGY, Assistant, ChatEvent, trim_history
from lynxlib.chat.settings import ChatSettings
from lynxlib.chat.tools import PickPrompts, PickResult, run_tools, search_and_pick
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import (
    ConfigError,
    LLMAuthError,
    LLMCallError,
    LLMDisabledError,
    LLMQuotaError,
    LLMRateLimitError,
    LLMTimeoutError,
    NotFound,
)
from lynxlib.db import Database
from lynxlib.db.settings import DbSettings
from lynxlib.llm import LLMResponse, Message, Purpose, StreamChunk, ToolCall, ToolSpec
from lynxlib.llm.fake import FakeCall, FakeLLM, tool_call
from lynxlib.llm.tools import Tool, ToolResult
from lynxlib.search.settings import SearchSettings
from lynxlib.search.tools import search_tools

ROOT = Path(__file__).resolve().parents[2]
SYSTEM = 'You find listings. Today is {today}. Never invent one. Reply as {"a": 1} {x}'
PROMPTS = PickPrompts(search="Make searches.", pick="Pick listings.")


def settings(**kw: Any) -> ChatSettings:
    return ChatSettings(_env_file=None, **kw)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


async def make_user(db: Database, clock: FixedClock, email: str = "a@example.com") -> int:
    async with db.session() as s, s.begin():
        values = {"email": email, "password_hash": "x", "created_at": clock.now()}
        return int(await s.scalar(insert(User).values(**values).returning(User.id)))


async def new_session(db: Database, clock: FixedClock) -> uuid.UUID:
    user = await make_user(db, clock, f"{uuid.uuid4().hex}@example.com")
    session = await store.create_session(db, user, clock.now())
    return session["id"]


@pytest.fixture
async def sid(db: Database, clock: FixedClock) -> uuid.UUID:
    return await new_session(db, clock)


@pytest.fixture
async def pooled(engine: AsyncEngine, db_url: str) -> AsyncIterator[Database]:
    """A real pool, so writes commit: its users, and with them their chats, are removed after."""
    database = Database.from_settings(DbSettings(_env_file=None), url=db_url)
    yield database
    await database.dispose()
    cleanup = Database.from_settings(DbSettings(_env_file=None), url=db_url)
    async with cleanup.session() as s, s.begin():
        await s.execute(delete(User).where(User.email.like("%@example.com")))
    await cleanup.dispose()


@pytest.fixture(params=[False, True], ids=["one-connection", "pool"])
def any_db(request: pytest.FixtureRequest) -> Database:
    return request.getfixturevalue("pooled" if request.param else "db")


def fake_tool(name: str, run: Any = None, **result: Any) -> Tool:
    async def answer(args: Mapping[str, Any]) -> ToolResult:
        if run is not None:
            return await run(args)
        return ToolResult(f'{{"from":"{name}"}}', **result)

    properties = {"query": {"type": "string"}}
    return Tool(ToolSpec(name, f"The {name} tool.", {"properties": properties}), answer)


def assistant(
    db: Database,
    llm: FakeLLM,
    clock: FixedClock,
    tools: Sequence[Tool] = (),
    **kw: Any,
) -> Assistant:
    return Assistant(
        db,
        llm,
        clock,
        settings(**kw),
        system_prompt=SYSTEM,
        tools=tools or [fake_tool("search_listings", ids=["j1"], count=1)],
    )


async def collect(bot: Assistant, sid: uuid.UUID, text: str) -> list[ChatEvent]:
    return [event async for event in bot.run(sid, text)]


async def saved(db: Database, sid: uuid.UUID) -> list[tuple[str, str, str]]:
    rows = await store.list_messages(db, sid)
    return [(r["role"], r["content"], r["status"]) for r in rows]


# --- the store ------------------------------------------------------------------------------------


async def test_sessions_are_per_user(db: Database, clock: FixedClock) -> None:
    a = await make_user(db, clock)
    b = await make_user(db, clock, "b@example.com")
    s = await store.create_session(db, a, clock.now())
    mid = await store.append_message(db, s["id"], "user", "Find me listings " * 10, clock.now())
    await store.append_message(db, s["id"], "assistant", "ok", clock.now(), tool_events=[{"n": 1}])
    [session] = await store.list_sessions(db, a)
    assert session["message_count"] == 2
    assert session["title"] == ("Find me listings " * 10)[:60]
    messages = await store.list_messages(db, s["id"])
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["id"] == mid
    assert messages[1]["tool_events"] == [{"n": 1}]
    assert await store.list_sessions(db, b) == []
    with pytest.raises(NotFound):
        await store.require_session(db, b, s["id"])
    with pytest.raises(NotFound):
        await store.delete_session(db, b, s["id"])
    assert (await store.require_session(db, a, s["id"]))["id"] == s["id"]
    await store.delete_session(db, a, s["id"])
    assert await store.list_sessions(db, a) == []


async def test_appending_to_a_deleted_session_is_not_found(db: Database, clock: FixedClock) -> None:
    with pytest.raises(NotFound):
        await store.append_message(db, uuid.uuid4(), "user", "hello", clock.now())
    async with db.read() as s:
        assert (await s.execute(select(store.ChatMessage.id))).all() == []


async def test_what_cannot_be_stored_is_made_storable(
    db: Database, clock: FixedClock, sid: uuid.UUID
) -> None:
    events = [{"a\0": "b\0\ud800", "n": float("nan"), "l": ["\udfff", 1.5, None, True]}]
    await store.append_message(db, sid, "user", "a\0b\ud800", clock.now(), tool_events=events)
    [message] = await store.list_messages(db, sid)
    assert message["content"] == "ab\ufffd"
    assert message["tool_events"] == [{"a": "b\ufffd", "n": None, "l": ["\ufffd", 1.5, None, True]}]


async def test_recent_messages_stop_where_nothing_older_can_fit(
    db: Database, clock: FixedClock, sid: uuid.UUID
) -> None:
    for i in range(6):
        await store.append_message(db, sid, "user", f"{i}" * 100, clock.now())

    async def first_letters(max_chars: int, max_messages: int) -> str:
        rows = await store.recent_messages(db, sid, max_chars, max_messages)
        return "".join(r["content"][0] for r in rows)

    assert await first_letters(10_000, 100) == "012345"
    # the one that crosses the limit is kept: trimming decides, not the query
    assert await first_letters(250, 100) == "345"
    assert await first_letters(10_000, 2) == "45"


# --- run_tools ------------------------------------------------------------------------------------


async def test_every_call_gets_a_result_and_a_fault_is_an_error() -> None:
    async def crash(_args: Mapping[str, Any]) -> ToolResult:
        raise RuntimeError("secret detail")

    tools = [fake_tool("ok"), fake_tool("crash", crash)]
    calls = [
        ToolCall("a", "nope", {}),
        ToolCall("b", "ok", ["not", "a", "mapping"]),  # type: ignore[arg-type]
        ToolCall("c", "crash", {}),
        ToolCall("d", "ok", {}),
    ]
    done = await run_tools(calls[:3], tools)
    assert done[0].error == "unknown tool 'nope'"
    assert done[1].error == "arguments must be an object"
    assert done[2].error and "secret" not in done[2].content
    assert all(r.error and json.loads(r.content) == {"error": r.error} for r in done)
    over = await run_tools(calls, tools)
    assert len(over) == 4
    assert over[3].error and "at most 3" in over[3].error


async def test_calls_run_together_keep_order_and_are_capped() -> None:
    barrier = asyncio.Barrier(3)  # only passes if all three run at the same time

    def waiting(name: str) -> Tool:
        async def run(_args: Mapping[str, Any]) -> ToolResult:
            await barrier.wait()
            return ToolResult(name)

        return fake_tool(name, run)

    tools = [waiting(f"t{i}") for i in range(4)]
    calls = [ToolCall(str(i), f"t{i}", {}) for i in range(4)]
    done = await asyncio.wait_for(run_tools(calls, tools), 5)
    assert [r.content for r in done[:3]] == ["t0", "t1", "t2"]
    assert done[3].error


async def test_calls_can_run_one_after_another() -> None:
    running = 0

    async def run(_args: Mapping[str, Any]) -> ToolResult:
        nonlocal running
        running += 1
        await asyncio.sleep(0)
        assert running == 1
        running -= 1
        return ToolResult("ok")

    calls = [ToolCall(str(i), "t", {}) for i in range(3)]
    done = await run_tools(calls, [fake_tool("t", run)], together=False)
    assert [r.error for r in done] == [None] * 3


# --- the assistant --------------------------------------------------------------------------------


@pytest.fixture
async def world(db: Database, llm: FakeLLM, clock: FixedClock) -> None:
    await ensure_trigram(db)
    now = clock.now()
    acme, beta = await add_site(db, "acme"), await add_site(db, "beta")
    python = {"llm": llm, "country": "DE", "description": "Build python services"}
    await add_listing(db, acme, "j1", "Python Developer", now, **python)
    await add_listing(
        db, acme, "j2", "Python Engineer", now, llm=llm, country="GB", description="Scripting"
    )
    await add_listing(
        db, beta, "j3", "Data Analyst", now, llm=llm, company="Beta", description="Analyse data"
    )


def make_tools(db: Database, llm: FakeLLM, clock: FixedClock, **kw: Any) -> Any:
    return partial(
        search_tools,
        settings=SearchSettings(_env_file=None),
        noun="listing",
        db=db,
        llm=llm,
        clock=clock,
        **kw,
    )


async def test_a_grounded_answer(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID, world: None
) -> None:
    answer = "Python Developer at Acme: https://x.test/j1"
    llm.push(tool_call("search_listings", query="python", country="DE"), answer)
    bot = assistant(db, llm, clock, make_tools(db, llm, clock)(SEARCH))
    events = await collect(bot, sid, "python please")
    types = [e.type for e in events]
    assert types[0] == "tool_call"
    assert types[-1] == "done"
    assert types.index("tool_result") < types.index("token")
    assert events[0].data == {
        "name": "search_listings",
        "arguments": {"query": "python", "country": "DE"},
    }
    result = next(e for e in events if e.type == "tool_result")
    assert result.data == {"name": "search_listings", "count": 1, "ids": ["j1"], "error": None}
    assert "".join(e.data["text"] for e in events if e.type == "token") == answer
    messages = await store.list_messages(db, sid)
    assert [(m["role"], m["status"]) for m in messages] == [
        ("user", "complete"),
        ("assistant", "complete"),
    ]
    assert events[-1].data == {"message_id": messages[1]["id"], "status": "complete"}
    assert messages[1]["content"] == answer
    assert messages[1]["tool_events"] == [
        {
            "name": "search_listings",
            "arguments": {"query": "python", "country": "DE"},
            "count": 1,
            "ids": ["j1"],
            "error": None,
        }
    ]
    first, second = llm.calls_for(Purpose.CHAT)
    assert first.messages[0].content == SYSTEM.replace("{today}", clock.now().date().isoformat())
    assert [t.name for t in first.tools][:2] == ["search_listings", "semantic_search"]
    assert [m.role for m in second.messages][-2:] == ["assistant", "tool"]
    assert "https://x.test/j1" in second.messages[-1].content


async def test_an_error_mid_turn_saves_what_was_said(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID
) -> None:
    def boom(_call: FakeCall) -> Any:
        raise RuntimeError("provider exploded")

    lead = LLMResponse(
        text="Let me look. ", tool_calls=(ToolCall("c1", "search_listings", {"query": "x"}),)
    )
    llm.push(lead, boom)
    events = await collect(assistant(db, llm, clock), sid, "hi")
    assert events[-1] == ChatEvent(
        "error", {"code": "internal", "message": "The assistant failed."}
    )
    assert await saved(db, sid) == [
        ("user", "hi", "complete"),
        ("assistant", "Let me look. ", "error"),
    ]


@pytest.mark.parametrize(
    ("error", "code", "shown"),
    [
        (LLMDisabledError("LLM calls are disabled"), "llm_disabled", True),
        (ConfigError("REDIS_URL is wrong"), "internal", False),
    ],
)
async def test_which_errors_a_user_is_told(
    db: Database,
    llm: FakeLLM,
    clock: FixedClock,
    sid: uuid.UUID,
    error: Exception,
    code: str,
    shown: bool,
) -> None:
    llm.push(error)
    [event] = await collect(assistant(db, llm, clock), sid, "hi")
    assert event.type == "error"
    assert event.data["code"] == code
    assert (event.data["message"] == str(error)) is shown
    # an empty reply that failed is kept too
    assert await saved(db, sid) == [("user", "hi", "complete"), ("assistant", "", "error")]


@pytest.mark.parametrize(
    "kind",
    [LLMCallError, LLMQuotaError, LLMRateLimitError, LLMTimeoutError, LLMAuthError],
)
async def test_the_providers_words_stay_out_of_the_chat(
    db: Database,
    llm: FakeLLM,
    clock: FixedClock,
    sid: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
    kind: type[LLMCallError],
) -> None:
    detail = "chat failed (quota): Quota exceeded for project_number:123456789"
    llm.push(kind(detail))
    [event] = await collect(assistant(db, llm, clock), sid, "hi")
    shown = "The language model is unavailable; try again later"
    assert event == ChatEvent("error", {"code": kind.code, "message": shown})
    [record] = [r for r in caplog.records if r.__dict__["lynx"][1] == "chat.llm_failed"]
    assert record.__dict__["lynx"][2]["error"] == detail


async def test_a_disabled_model_and_a_too_large_message(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID
) -> None:
    llm.enabled = False
    [event] = await collect(assistant(db, llm, clock), sid, "hi")
    assert event.data["code"] == "llm_disabled"
    llm.enabled = True
    [event] = await collect(assistant(db, llm, clock), sid, "x" * 100_000)
    assert event.data["code"] == "llm_budget"


async def test_closing_the_stream_saves_one_partial_message(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID
) -> None:
    llm.push("a fairly long answer that streams in several chunks")
    stream = assistant(db, llm, clock).run(sid, "hi")
    first = await anext(stream)
    assert first.type == "token"
    await stream.aclose()
    assert await saved(db, sid) == [
        ("user", "hi", "complete"),
        ("assistant", first.data["text"], "partial"),
    ]


async def test_closing_between_tool_events_saves_one_partial_message(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID
) -> None:
    llm.push(tool_call("search_listings", query="x"))
    stream = assistant(db, llm, clock).run(sid, "hi")
    assert (await anext(stream)).type == "tool_call"
    await stream.aclose()
    assert await saved(db, sid) == [("user", "hi", "complete"), ("assistant", "", "partial")]


async def test_closing_after_the_last_event_saves_nothing_more(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID
) -> None:
    llm.push("ok")
    stream = assistant(db, llm, clock).run(sid, "hi")
    async for event in stream:
        if event.type == "done":
            break
    await stream.aclose()
    assert await saved(db, sid) == [("user", "hi", "complete"), ("assistant", "ok", "complete")]


class HangingLLM(FakeLLM):
    """Streams one piece, then nothing more."""

    def __init__(self) -> None:
        super().__init__()
        self.closed = False
        self.streaming = asyncio.Event()

    async def _stream(self, messages: Any, **_kw: Any) -> AsyncGenerator[StreamChunk]:
        try:
            yield StreamChunk(delta="half an")
            self.streaming.set()
            await asyncio.Event().wait()
        finally:
            self.closed = True


async def test_cancelling_the_turn_saves_one_partial_message_and_closes_the_model_stream(
    any_db: Database, clock: FixedClock
) -> None:
    db = any_db
    sid = await new_session(db, clock)
    llm = HangingLLM()
    bot = assistant(db, llm, clock)
    turn = asyncio.create_task(collect(bot, sid, "hi"))
    await asyncio.wait_for(llm.streaming.wait(), 5)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert llm.closed
    assert await saved(db, sid) == [
        ("user", "hi", "complete"),
        ("assistant", "half an", "partial"),
    ]


async def test_closing_the_stream_closes_the_model_stream(
    db: Database, clock: FixedClock, sid: uuid.UUID
) -> None:
    llm = HangingLLM()
    stream = assistant(db, llm, clock).run(sid, "hi")
    await anext(stream)
    await stream.aclose()
    assert llm.closed


async def test_a_turn_cancelled_while_waiting_saves_nothing(
    pooled: Database, clock: FixedClock
) -> None:
    sid = await new_session(pooled, clock)
    bot = assistant(pooled, FakeLLM(["the first answer, in pieces"]), clock)
    first = bot.run(sid, "first")
    await anext(first)
    waiting = asyncio.create_task(collect(bot, sid, "second"))
    await asyncio.sleep(0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    async for _ in first:
        pass
    assert [r[1] for r in await saved(pooled, sid)] == ["first", "the first answer, in pieces"]


async def cancel_when(started: asyncio.Event, bot: Assistant, sid: uuid.UUID) -> None:
    turn = asyncio.create_task(collect(bot, sid, "hi"))
    await asyncio.wait_for(started.wait(), 5)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn


async def hang(started: asyncio.Event, stopped: list[bool]) -> Any:
    started.set()
    try:
        await asyncio.Event().wait()
    finally:
        stopped.append(True)


async def test_cancelling_during_a_tool_call_keeps_what_was_said(
    any_db: Database, clock: FixedClock
) -> None:
    sid = await new_session(any_db, clock)
    started, stopped = asyncio.Event(), []
    tool = fake_tool("t", lambda _args: hang(started, stopped))
    lead = LLMResponse(text="Let me look. ", tool_calls=(ToolCall("c", "t", {}),))
    await cancel_when(started, assistant(any_db, FakeLLM([lead]), clock, [tool]), sid)
    assert stopped
    assert await saved(any_db, sid) == [
        ("user", "hi", "complete"),
        ("assistant", "Let me look. ", "partial"),
    ]


async def test_cancelling_during_the_history_read_still_saves_the_question(
    any_db: Database, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = await new_session(any_db, clock)
    started, stopped = asyncio.Event(), []
    monkeypatch.setattr(store, "recent_messages", lambda *_args: hang(started, stopped))
    llm = FakeLLM()
    await cancel_when(started, assistant(any_db, llm, clock), sid)
    assert llm.calls == []
    assert await saved(any_db, sid) == [("user", "hi", "complete"), ("assistant", "", "partial")]


class SilentLLM(FakeLLM):
    """Never gets to a first piece."""

    def __init__(self) -> None:
        super().__init__()
        self.streaming = asyncio.Event()
        self.stopped: list[bool] = []

    async def _stream(self, messages: Any, **_kw: Any) -> AsyncGenerator[StreamChunk]:
        yield await hang(self.streaming, self.stopped)


async def test_cancelling_the_first_wait_for_the_model_saves_one_partial_message(
    any_db: Database, clock: FixedClock
) -> None:
    sid = await new_session(any_db, clock)
    llm = SilentLLM()
    await cancel_when(llm.streaming, assistant(any_db, llm, clock), sid)
    assert llm.stopped
    assert await saved(any_db, sid) == [("user", "hi", "complete"), ("assistant", "", "partial")]


async def test_a_turn_cancelled_again_while_saving_still_saves_and_frees_the_session(
    pooled: Database, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server may cancel a disconnected request over and over."""
    sid = await new_session(pooled, clock)
    release = asyncio.Event()
    append = store.append_message

    async def slow(db: Database, sid: uuid.UUID, role: str, *args: Any, **kw: Any) -> int:
        if role == "assistant":
            await release.wait()
        return await append(db, sid, role, *args, **kw)

    monkeypatch.setattr(store, "append_message", slow)
    llm = HangingLLM()
    turn = asyncio.create_task(collect(assistant(pooled, llm, clock), sid, "hi"))
    await asyncio.wait_for(llm.streaming.wait(), 5)
    for _ in range(3):
        turn.cancel()
        await asyncio.sleep(0.01)
    assert turn.done()
    second_llm = FakeLLM(["second answer"])
    second = asyncio.create_task(collect(assistant(pooled, second_llm, clock), sid, "again"))
    await asyncio.sleep(0.05)
    assert second_llm.calls == []  # the first is not saved yet
    release.set()
    await asyncio.wait_for(second, 5)
    assert [r[1] for r in await saved(pooled, sid)] == ["hi", "half an", "again", "second answer"]


async def test_the_question_is_saved_before_the_reply_however_slow(
    pooled: Database, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = await new_session(pooled, clock)
    release = asyncio.Event()
    append = store.append_message

    async def slow(db: Database, sid: uuid.UUID, role: str, *args: Any, **kw: Any) -> int:
        if role == "user":
            await release.wait()
        return await append(db, sid, role, *args, **kw)

    monkeypatch.setattr(store, "append_message", slow)
    llm = FakeLLM(["a reply long enough for two pieces"])
    stream = assistant(pooled, llm, clock).run(sid, "hi")
    await anext(stream)  # the first piece does not wait for the save
    closing = asyncio.create_task(stream.aclose())
    await asyncio.sleep(0.05)
    assert not closing.done()
    release.set()
    await asyncio.wait_for(closing, 5)
    assert [r[0] for r in await saved(pooled, sid)] == ["user", "assistant"]


async def test_no_reply_is_saved_without_its_question(
    pooled: Database, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = await new_session(pooled, clock)
    append = store.append_message

    async def failing(db: Database, sid: uuid.UUID, role: str, *args: Any, **kw: Any) -> int:
        if role == "user":
            raise OSError("connection lost")
        return await append(db, sid, role, *args, **kw)

    monkeypatch.setattr(store, "append_message", failing)
    events = await collect(assistant(pooled, FakeLLM(["ok"]), clock), sid, "hi")
    assert events[-1] == ChatEvent(
        "error", {"code": "internal", "message": "The assistant failed."}
    )
    assert await saved(pooled, sid) == []


async def test_a_session_deleted_meanwhile_ends_the_turn_cleanly(
    any_db: Database, clock: FixedClock
) -> None:
    db = any_db
    user = await make_user(db, clock, f"{uuid.uuid4().hex}@example.com")
    sid = (await store.create_session(db, user, clock.now()))["id"]
    llm = FakeLLM(["a reply long enough for two pieces"])
    stream = assistant(db, llm, clock).run(sid, "hi")
    events = [await anext(stream)]
    await store.delete_session(db, user, sid)
    events += [event async for event in stream]
    assert events[-1].type == "error"
    assert events[-1].data["code"] == "not_found"
    assert "done" not in {e.type for e in events}
    gone = await collect(assistant(db, FakeLLM(["ok"]), clock), sid, "hi")
    assert gone[-1].data["code"] == "not_found"


async def test_a_second_message_waits_for_or_sees_the_first(
    pooled: Database, clock: FixedClock
) -> None:
    sid = await new_session(pooled, clock)
    llm = FakeLLM(["first answer, in several pieces", "second answer"])
    bot = assistant(pooled, llm, clock)
    first = bot.run(sid, "first question")
    await anext(first)
    second = asyncio.create_task(collect(bot, sid, "second question"))
    other = await new_session(pooled, clock)
    await asyncio.sleep(0.05)
    assert len(llm.calls) == 1  # the second turn waits
    elsewhere = FakeLLM(["not held up"])
    await asyncio.wait_for(collect(assistant(pooled, elsewhere, clock), other, "x"), 5)
    async for _ in first:
        pass
    await asyncio.wait_for(second, 5)
    assert [r[1] for r in await saved(pooled, sid)] == [
        "first question",
        "first answer, in several pieces",
        "second question",
        "second answer",
    ]
    sent = llm.calls_for(Purpose.CHAT)[1].messages
    assert [(m.role, m.content) for m in sent[1:]] == [
        ("user", "first question"),
        ("assistant", "first answer, in several pieces"),
        ("user", "second question"),
    ]
    gc.collect()
    assert sid not in assistant_module._locks  # dropped when unused


async def test_the_last_round_offers_no_tools_and_the_limit_apologises(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID
) -> None:
    llm.push(tool_call("search_listings", query="a"), tool_call("search_listings", query="b"))
    events = await collect(assistant(db, llm, clock, chat_max_rounds=2), sid, "loop")
    assert [e.type for e in events].count("tool_call") == 2
    assert events[-1].type == "done"
    assert (await saved(db, sid))[-1] == ("assistant", APOLOGY, "complete")
    first, last = llm.calls_for(Purpose.CHAT)
    assert first.tools
    assert last.tools == []


async def test_what_cannot_be_stored_does_not_fail_a_turn(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID
) -> None:
    async def run(_args: Mapping[str, Any]) -> ToolResult:
        return ToolResult("res\0\ud800", ids=["i\0\ud800"], count=1)

    llm.push(tool_call("t", query="q\0\udfff"), "answer\0 \ud800")
    events = await collect(
        assistant(db, llm, clock, [fake_tool("t", run)]), sid, "question\0\ud800"
    )
    assert events[-1].type == "done"
    for event in events:
        json.dumps(event.data, ensure_ascii=False).encode()  # an app can send every event
    messages = await store.list_messages(db, sid)
    assert messages[0]["content"] == "question\ufffd"
    assert messages[1]["content"] == "answer \ufffd"
    assert messages[1]["tool_events"][0]["ids"] == ["i\ufffd"]
    sent = llm.calls_for(Purpose.CHAT)[1].messages
    assert sent[-1].content == "res\ufffd"


def _hist() -> list[Message]:
    call = ToolCall("c1", "search_listings", {"query": "q" * 50})
    return [
        Message("system", "sys"),
        Message("user", "old question " * 10),
        Message("assistant", "", tool_calls=(call,)),
        Message("tool", "result " * 20, tool_call_id="c1", name="search_listings"),
        Message("assistant", "old answer " * 10),
        Message("user", "new question"),
    ]


@pytest.mark.parametrize("budget", range(0, 400, 15))
def test_trim_keeps_tool_pairs_together(budget: int) -> None:
    out = trim_history(_hist(), budget, 3.0)
    assert out[0].role == "system"
    assert out[-1].content == "new question"
    for i, m in enumerate(out):
        if m.role == "tool":
            assert out[i - 1].tool_calls or out[i - 1].role == "tool"
        if m.tool_calls:
            assert out[i + 1].role == "tool"


def test_trim_drops_oldest_first() -> None:
    assert len(trim_history(_hist(), 10_000, 3.0)) == 6
    assert [m.role for m in trim_history(_hist(), 15, 3.0)] == ["system", "user"]


async def test_history_is_trimmed_to_the_budget(
    db: Database, llm: FakeLLM, clock: FixedClock, sid: uuid.UUID
) -> None:
    for i in range(6):
        for role in ("user", "assistant"):
            await store.append_message(db, sid, role, f"{role} {i} " + "x" * 200, clock.now())
    llm.push("ok")
    await collect(assistant(db, llm, clock, chat_history_budget=600), sid, "latest")
    sent = llm.calls_for(Purpose.CHAT)[0].messages
    assert sent[0].role == "system"
    assert sent[-1].content == "latest"
    assert sent[-2].content.startswith("assistant 5")
    assert all("user 0" not in m.content for m in sent)
    assert len(sent) < 14


def test_two_tools_of_one_name_are_refused(llm: FakeLLM, clock: FixedClock) -> None:
    with pytest.raises(ValueError, match="name"):
        assistant(None, llm, clock, [fake_tool("a"), fake_tool("a")])  # type: ignore[arg-type]


def test_importing_the_package_registers_no_table() -> None:
    code = (
        "import lynxlib.deps, lynxlib.chat; from lynxlib.db import Base; "
        "print([t for t in Base.metadata.tables if t.startswith('chat')])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, check=True
    )
    assert out.stdout.strip() == "[]"


# --- search and pick ------------------------------------------------------------------------------


@pytest.fixture
def cache() -> Cache:
    return Cache()


class Picker:
    """`search_and_pick` over the listings of `world`."""

    def __init__(self, db: Database, llm: FakeLLM, cache: Cache, clock: FixedClock) -> None:
        self.llm = llm
        self.cache = cache
        self.tools = make_tools(db, llm, clock)

    async def __call__(self, query: str = "python", **kw: Any) -> PickResult:
        kw = {"prompts": PROMPTS, "limit": 10, "ttl_s": 600, "search_type": SEARCH, **kw}
        return await search_and_pick(
            self.llm,
            self.cache,
            search_tools=self.tools,
            query=query,
            together=False,
            **kw,
        )


@pytest.fixture
def pick(db: Database, llm: FakeLLM, cache: Cache, clock: FixedClock, world: None) -> Picker:
    return Picker(db, llm, cache, clock)


def search(query: str = "python", **args: Any) -> LLMResponse:
    return tool_call("search_listings", query=query, **args)


def show(refs: Any, explanation: str = "Best fit") -> LLMResponse:
    return tool_call("show", refs=refs, explanation=explanation)


def ids(result: PickResult) -> list[str]:
    return [item["id"] for item in result.items]


async def test_forced_filters_hold_and_unknown_refs_are_dropped(pick: Picker) -> None:
    pick.llm.push(search(country="GB"), show([1, 99, 1, 0, -1, float("nan"), "1", True]))
    result = await pick(forced_filters={"country": "DE"})
    assert ids(result) == ["j1"]
    assert "snippet" not in result.items[0]
    assert result.explanation == "Best fit"
    assert result.has_more is False


async def test_excluded_ids_and_has_more(pick: Picker) -> None:
    pick.llm.push(search(""), show([3, 2, 1]))
    page = await pick("anything", limit=1)
    assert len(page.items) == 1
    assert page.has_more is True
    [first] = ids(page)
    pick.llm.push(search(""), show([2, 1]))
    rest = await pick("anything", exclude_ids=[first])
    assert len(rest.items) == 2
    assert first not in ids(rest)
    assert rest.has_more is False


async def test_the_pick_model_sees_numbered_candidates_of_the_search_type(pick: Picker) -> None:
    both = LLMResponse(
        tool_calls=(
            ToolCall("a", "search_listings", {"query": "python"}),
            ToolCall("b", "semantic_search", {"query": "analyse data"}),
        )
    )
    pick.llm.push(both, show([1]))
    await pick()
    first, second = pick.llm.calls_for(Purpose.CHAT)
    assert [t.name for t in first.tools] == ["search_listings", "semantic_search"]
    assert [m.content for m in first.messages] == [PROMPTS.search, "python"]
    assert [t.name for t in second.tools] == ["show"]
    assert second.messages[0].content == PROMPTS.pick
    request, _, listed = second.messages[1].content.partition("\n\nCandidates: ")
    assert request == "Request: python"
    candidates = json.loads(listed)
    assert [c["ref"] for c in candidates] == list(range(1, len(candidates) + 1))
    assert set(candidates[0]) == {"ref", "title", "snippet"}
    # the top of each search comes first
    assert candidates[1]["title"] == "Data Analyst"


def listed(pick: Picker) -> list[dict[str, Any]]:
    """The candidates the picking model was last shown."""
    content = pick.llm.calls_for(Purpose.CHAT)[-1].messages[1].content
    return json.loads(content.partition("\n\nCandidates: ")[2])


async def test_the_app_names_what_else_the_pick_needs(pick: Picker) -> None:
    pick.llm.push(search(country="DE"), show([1]))
    await pick()
    assert set(listed(pick)[0]) == {"ref", "title", "snippet"}
    columns = ("title", "company", "location", "remote", "salary_text")
    pick.llm.push(search(country="DE"), show([1]))
    await pick(candidate_columns=columns)  # not answered from the cache
    assert not pick.llm.queue
    # what is empty is left out; False says something
    [candidate] = listed(pick)
    assert candidate == {
        "ref": 1,
        "title": "Python Developer",
        "company": "Acme",
        "remote": False,
        "snippet": "Build python services",
    }


@pytest.mark.parametrize("column", ["salary_max", "description", "planet"])
async def test_a_candidate_column_no_search_returns_is_refused(pick: Picker, column: str) -> None:
    with pytest.raises(ValueError, match=column):
        await pick(candidate_columns=("company", column))
    assert pick.llm.calls_for(Purpose.CHAT) == []


async def test_decimals_are_numbers(pick: Picker, db: Database) -> None:
    async with db.session() as s, s.begin():
        await s.execute(update(Listing).where(Listing.id == "j1").values(salary_max=120000.5))
    st = replace(SEARCH, summary=(*SEARCH.summary, "salary_max"))
    pick.llm.push(search(country="DE"), show([1]))
    result = await pick(search_type=st, candidate_columns=("salary_max",))
    assert result.items[0]["salary_max"] == 120000.5
    assert listed(pick)[0]["salary_max"] == 120000.5
    assert await pick(search_type=st, candidate_columns=("salary_max",)) == result


@pytest.mark.parametrize(
    ("last", "cached"),
    [
        (show([], "None fit"), True),
        ("a text answer", False),
        (show([99]), False),
        (show("1"), False),
        (LLMCallError("timed out"), False),
    ],
)
async def test_matches_never_turn_into_an_empty_answer(
    pick: Picker, last: Any, cached: bool
) -> None:
    pick.llm.push(search(), last)
    result = await pick()
    assert sorted(ids(result)) == ["j1", "j2"]
    assert result.explanation == PROMPTS.closest
    if not cached:
        pick.llm.push(search(), show([1], "Now it works"))
        assert (await pick()).explanation == "Now it works"
    else:
        assert await pick() == result
    assert not pick.llm.queue


async def test_only_what_the_searches_returned_can_be_shown(pick: Picker) -> None:
    pick.llm.push(tool_call("get_listing", id="j1"))
    result = await pick()
    assert (result.items, result.explanation) == ([], PROMPTS.failed)
    assert len(pick.llm.calls_for(Purpose.CHAT)) == 1  # no candidates, so nothing to pick from


async def test_when_every_search_fails_it_says_so(pick: Picker) -> None:
    pick.llm.push(search(sort="random"))
    assert (await pick()).explanation == PROMPTS.failed


@pytest.mark.parametrize("reason", ["length", "content_filter"])
async def test_a_cut_off_decline_is_not_cached(pick: Picker, reason: str) -> None:
    pick.llm.push(LLMResponse(text="I can only", finish_reason=reason), "I only find listings.")
    assert (await pick("a poem")).explanation == "I can only"
    assert (await pick("a poem")).explanation == "I only find listings."


async def test_an_empty_stored_message_is_not_sent_to_the_model(
    db: Database, clock: FixedClock
) -> None:
    sid = await new_session(db, clock)
    await store.append_message(db, sid, "user", "Hello", clock.now())
    await store.append_message(db, sid, "assistant", "", clock.now(), status="error")
    llm = FakeLLM(["Hi"])
    await collect(assistant(db, llm, clock), sid, "Again")
    [call] = llm.calls
    assert [m.content for m in call.messages][1:] == ["Hello", "Again"]


async def test_finding_nothing_is_cached_but_a_failed_search_is_not(pick: Picker) -> None:
    pick.llm.push(search("zzzzzz"))
    nothing = await pick("nothing like this")
    assert (nothing.items, nothing.explanation) == ([], PROMPTS.no_result)
    assert await pick("Nothing  like THIS") == nothing
    assert len(pick.llm.calls_for(Purpose.CHAT)) == 1

    pick.llm.push(search(sort="random"), search(sort="random"))
    for _ in range(2):
        assert (await pick("broken")).items == []
    assert not pick.llm.queue

    partly = LLMResponse(
        tool_calls=(
            ToolCall("a", "search_listings", {"query": "python"}),
            ToolCall("b", "search_listings", {"query": "python", "sort": "random"}),
        )
    )
    pick.llm.push(partly, show([1]), partly, show([1]))
    for _ in range(2):
        assert (await pick("partly")).items
    assert not pick.llm.queue


async def test_a_decline_is_cached_and_silence_is_not(pick: Picker) -> None:
    pick.llm.push("I can only find listings.")
    declined = await pick("a poem")
    assert declined.explanation == "I can only find listings."
    assert await pick("a poem") == declined
    pick.llm.push("  ", "")
    for _ in range(2):
        assert (await pick("a song")).explanation == PROMPTS.no_result
    assert not pick.llm.queue


async def test_more_calls_than_are_run_do_not_stop_the_caching(pick: Picker) -> None:
    calls = tuple(ToolCall(str(i), "search_listings", {"query": "python"}) for i in range(4))
    pick.llm.push(LLMResponse(tool_calls=calls), show([1]))
    assert await pick() == await pick()
    assert not pick.llm.queue


async def test_repeats_are_cached_as_copies_and_keyed_by_what_shapes_them(pick: Picker) -> None:
    pick.llm.push(search(), show([1]))
    result = await pick("Python  listings")
    again = await pick("python listings")
    assert again == result
    json.dumps(result.items)  # the same plain values, cached or not
    again.items[0]["title"] = "changed"
    again.items.clear()
    assert await pick("python listings") == result
    assert len(pick.llm.calls_for(Purpose.CHAT)) == 2
    assert pick.cache.local_stats["cache_hit:pick"] == 2
    assert pick.cache.local_stats["cache_miss:pick"] == 1

    for change in (
        {"forced_filters": {"country": "DE"}},
        {"exclude_ids": ["j2"]},
        {"limit": 9},
        {"prompts": PickPrompts(search="Other.", pick=PROMPTS.pick)},
        {"prompts": PickPrompts(search=PROMPTS.search, pick="Other.")},
    ):
        pick.llm.push(search(), show([1]))
        await pick("python listings", **change)
        assert not pick.llm.queue, change
    pick.llm.model_name = "another"
    pick.llm.push(search(), show([1]))
    await pick("python listings")
    assert not pick.llm.queue


async def test_no_cache_without_a_time_to_live(pick: Picker) -> None:
    pick.llm.push(search(), show([1]), search(), show([1]))
    await pick(ttl_s=0)
    await pick(ttl_s=0)
    assert not pick.llm.queue


async def test_a_disabled_model_answers_nothing_even_from_the_cache(pick: Picker) -> None:
    pick.llm.push(search(), show([1]))
    await pick()
    pick.llm.enabled = False
    with pytest.raises(LLMDisabledError):
        await pick()


async def test_a_maker_with_a_search_type_of_its_own_is_refused(pick: Picker) -> None:
    pick.tools = partial(pick.tools.func, SEARCH, **pick.tools.keywords)
    with pytest.raises(TypeError):
        await pick()
    assert pick.llm.calls_for(Purpose.CHAT) == []


async def test_a_forced_filter_that_restricts_nothing_is_refused(pick: Picker) -> None:
    with pytest.raises(ValueError, match="forced_filters"):
        await pick(forced_filters={"planet": "Mars"})
    assert pick.llm.calls_for(Purpose.CHAT) == []
