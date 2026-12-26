"""The OpenAI-compatible client, run with the real `openai` SDK against a loopback server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import subprocess
import sys
import traceback
from collections.abc import AsyncIterator, Iterator
from typing import Any

import openai
import pytest
from fake_openai import (
    CUT,
    FakeOpenAI,
    call,
    chunk,
    completion,
    embeddings,
    error,
    page,
    signature,
    stream,
    usage_chunk,
)

from lynxlib.core.errors import (
    LLMAuthError,
    LLMCallError,
    LLMDisabledError,
    LLMQuotaError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from lynxlib.core.log import JsonFormatter
from lynxlib.llm import (
    LLMClient,
    LLMSettings,
    MemoryUsageSink,
    Message,
    Purpose,
    ToolCall,
    ToolSpec,
    Usage,
    build_llm,
)
from lynxlib.llm.client import OpenAIClient, classify_error, retry_hint_s
from lynxlib.llm.wire import join_tool_call_pieces, parse_tool_calls, to_wire

MSG = [Message("user", "hello")]
KEYS = ["key-one-secret", "key-two-secret"]
DAILY = "Quota exceeded. quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"
BUSY = "Resource has been exhausted (e.g. check quota)."
VEC = [3.0, 4.0, 0.0, 0.0]


class Harness:
    """Builds clients pointed at the fake server and closes them afterwards."""

    def __init__(self, server: FakeOpenAI) -> None:
        self.server = server
        self.clients: list[OpenAIClient] = []
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def client(self, **over: Any) -> OpenAIClient:
        values: dict[str, Any] = {
            "llm_enabled": True,
            "llm_api_keys": KEYS,
            "llm_base_url": self.server.base_url,
            "llm_backoff_base_s": 1.0,
            "llm_embed_api_keys": KEYS,
            "llm_embed_base_url": self.server.base_url,
            "llm_embed_batch": 2,
            "llm_embed_dim": 4,
        }
        settings = LLMSettings(_env_file=None, **{**values, **over})
        client = OpenAIClient(settings, sink=MemoryUsageSink(), sleep=self.sleep)
        self.clients.append(client)
        return client


@pytest.fixture
def server() -> Iterator[FakeOpenAI]:
    with FakeOpenAI() as fake:
        yield fake


@pytest.fixture
async def harness(server: FakeOpenAI) -> AsyncIterator[Harness]:
    made = Harness(server)
    yield made
    for client in made.clients:
        await client.aclose()


def _records(client: OpenAIClient) -> list[Any]:
    sink = client.sink
    assert isinstance(sink, MemoryUsageSink)
    return sink.records


# --- gates and setup ------------------------------------------------------------------------


async def test_disabled_flag_raises_before_any_io(harness: Harness) -> None:
    client = harness.client(llm_enabled=False)
    with pytest.raises(LLMDisabledError):
        await client.generate(MSG, purpose=Purpose.CHAT)
    with pytest.raises(LLMDisabledError):
        await anext(client.stream(MSG, purpose=Purpose.CHAT))
    with pytest.raises(LLMDisabledError):
        await client.embed(["x"], task="query")
    assert client._clients == {}
    assert harness.server.requests == []


async def test_missing_keys_is_disabled(harness: Harness) -> None:
    client = harness.client(llm_api_keys=[])
    with pytest.raises(LLMDisabledError, match="LLM_API_KEYS") as caught:
        await client.generate(MSG, purpose=Purpose.CHAT)
    assert caught.value.code == "llm_unconfigured"
    assert harness.server.requests == []


async def test_chat_keys_are_never_used_for_embeddings(harness: Harness) -> None:
    client = harness.client(llm_embed_api_keys=[])
    client.ensure_ready()
    with pytest.raises(LLMDisabledError, match="LLM_EMBED_API_KEYS") as caught:
        client.ensure_ready(Purpose.EMBEDDING)
    assert caught.value.code == "llm_unconfigured"
    for task in ("query", "document"):
        with pytest.raises(LLMDisabledError, match="LLM_EMBED_API_KEYS"):
            await client.embed(["x"], task=task)  # type: ignore[arg-type]
    assert harness.server.requests == []


async def test_embeddings_need_only_their_own_keys(harness: Harness) -> None:
    client = harness.client(llm_api_keys=[], llm_embed_api_keys=["embed-only"])
    client.prepare()
    assert client._clients == {}
    client.ensure_ready(Purpose.EMBEDDING)
    harness.server.push(embeddings(VEC), embeddings(VEC))
    assert len(await client.embed(["a"], task="document")) == 1
    assert len(await client.embed(["b"], task="query")) == 1
    assert harness.server.keys_used() == ["embed-only"] * 2
    with pytest.raises(LLMDisabledError, match="LLM_API_KEYS"):
        client.ensure_ready()
    with pytest.raises(LLMDisabledError, match="LLM_API_KEYS"):
        await client.generate(MSG, purpose=Purpose.CHAT)
    assert len(harness.server.requests) == 2


@pytest.mark.parametrize(
    ("unset", "purpose"),
    [
        (["llm_model"], Purpose.CHAT),
        (["llm_embed_model", "llm_embed_query_model"], Purpose.EMBEDDING),
    ],
)
def test_a_missing_model_name_is_unconfigured(
    harness: Harness, unset: list[str], purpose: Purpose
) -> None:
    client = harness.client(**dict.fromkeys(unset, ""))
    client.ensure_ready(Purpose.CHAT if purpose is Purpose.EMBEDDING else Purpose.EMBEDDING)
    with pytest.raises(LLMDisabledError) as caught:
        client.ensure_ready(purpose)
    assert caught.value.code == "llm_unconfigured"


def test_prepare_builds_clients_only_when_enabled_and_keyed(harness: Harness) -> None:
    client = harness.client()
    client.prepare()
    assert len(client._clients) == 2  # chat and embeddings share a key's client
    for off in (harness.client(llm_enabled=False), harness.client(llm_api_keys=[])):
        off.prepare()
        assert off._clients == {}


def test_build_llm_paces_at_the_configured_rate() -> None:
    client = build_llm(LLMSettings(_env_file=None, llm_rpm=30), sink=MemoryUsageSink())
    assert isinstance(client, OpenAIClient)
    assert client.pacer._interval == 2.0


async def test_aclose_closes_every_sdk_client(harness: Harness) -> None:
    client: LLMClient = harness.client()
    assert isinstance(client, OpenAIClient)
    client.prepare()
    built = list(client._clients.values())
    await client.aclose()
    assert built and all(c.is_closed() for c in built)
    assert client._clients == {}


def test_importing_the_package_does_not_load_the_sdk() -> None:
    code = "import sys, lynxlib.llm; sys.exit('openai' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


async def test_the_pacer_is_taken_once_per_attempt(harness: Harness) -> None:
    class Spy:
        calls = 0

        async def acquire(self, cost: int = 1) -> None:
            self.calls += 1

    client = harness.client()
    client.pacer = spy = Spy()  # type: ignore[assignment]
    harness.server.push(error(503, "down"), error(503, "down"), completion())
    await client.generate(MSG, purpose=Purpose.REVIEW)
    assert spy.calls == 3


# --- requests and replies -------------------------------------------------------------------


async def test_the_cost_and_time_of_a_call_are_recorded(harness: Harness) -> None:
    client = harness.client()
    priced = completion()
    assert isinstance(priced.payload, dict)
    priced.payload["usage"]["cost"] = 0.0004  # not every provider says
    harness.server.push(priced, completion())
    for _ in range(2):
        await client.generate(MSG, purpose=Purpose.CHAT)
    assert [record.cost for record in _records(client)] == [0.0004, None]
    assert all(0 < record.seconds < 30 for record in _records(client))


async def test_chat_request_and_reply(harness: Harness) -> None:
    client = harness.client(llm_temperature=0.2)
    harness.server.push(completion("hi"))
    resp = await client.generate(MSG, purpose=Purpose.CHAT, max_output_tokens=50)
    assert (resp.text, resp.model, resp.usage) == ("hi", "fake-model", Usage(11, 3))
    (request,) = harness.server.requests
    assert request.path == "/v1/chat/completions"
    assert request.api_key in KEYS
    assert request.body == {
        "model": "gemini-3.5-flash-lite",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 50,
        "reasoning_effort": "none",
        "temperature": 0.2,
    }


async def test_tool_calls_and_wire_format(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(completion("", [call("c1", "search", '{"q": "py"}')]))
    tools = [ToolSpec("search", "find pages", {"type": "object"})]
    resp = await client.generate(
        MSG, purpose=Purpose.CHAT, tools=tools, json_schema={"type": "object"}
    )
    (got,) = resp.tool_calls
    assert (got.id, got.name, got.arguments) == ("c1", "search", {"q": "py"})
    assert got.extra == {"extra_content": signature("sig")}
    body = harness.server.requests[0].body
    assert body["tools"][0]["function"]["name"] == "search"
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "output", "schema": {"type": "object"}},
    }


async def test_a_tool_result_goes_back_with_the_signature(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(completion(None, [call("c1", "search", "{}")]), completion("done"))
    first = await client.generate(MSG, purpose=Purpose.AGENT)
    history = [
        *MSG,
        Message("assistant", "", first.tool_calls),
        Message("tool", "found", tool_call_id="c1", name="search"),
    ]
    assert (await client.generate(history, purpose=Purpose.AGENT)).text == "done"


def test_provider_extras_survive_a_tool_round_trip() -> None:
    raw = [
        {
            "id": "1",
            "type": "function",
            "function": {"name": "f", "arguments": '{"a":1}'},
            "extra_content": {"google": {"thought_signature": "sig"}},
        }
    ]
    calls = parse_tool_calls(raw)
    wire = to_wire([Message("assistant", "", calls)])
    assert wire[0]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig"}}


def test_parse_tool_calls_fills_gaps() -> None:
    raw = [{"index": 3, "function": {"name": "f", "arguments": "[1]"}}, {"function": None}]
    assert parse_tool_calls(raw) == (
        ToolCall("call_0", "f", {"value": [1]}),
        ToolCall("call_1", "", {}),
    )
    assert parse_tool_calls([{"function": {"arguments": "{"}}])[0].arguments == {"_raw": "{"}
    assert parse_tool_calls(None) == ()


def test_to_wire_roundtrip() -> None:
    wire = to_wire([Message("tool", "res", tool_call_id="c1", name="search")])
    assert wire == [{"role": "tool", "content": "res", "tool_call_id": "c1", "name": "search"}]


@pytest.mark.parametrize(
    "body",
    [
        {"choices": []},
        {"choices": [{"index": 0, "message": {"role": "assistant", "content": None}}]},
        {"choices": [{"index": 0, "finish_reason": "content_filter"}]},
        {},
    ],
)
async def test_blocked_or_empty_reply_is_empty_text(harness: Harness, body: dict[str, Any]) -> None:
    client = harness.client()
    reply = completion()
    reply.payload = body
    harness.server.push(reply)
    resp = await client.generate(MSG, purpose=Purpose.CHAT)
    assert (resp.text, resp.tool_calls) == ("", ())
    (record,) = _records(client)
    assert resp.usage == Usage(record.estimated_input_tokens, 0)
    assert record.input_tokens == record.estimated_input_tokens > 0


async def test_the_output_limit_can_be_sent_as_max_completion_tokens(harness: Harness) -> None:
    client = harness.client(llm_max_tokens_param="max_completion_tokens")
    harness.server.push(completion(), stream(chunk("ok")))
    await client.generate(MSG, purpose=Purpose.CHAT, max_output_tokens=50)
    [c async for c in client.stream(MSG, purpose=Purpose.CHAT, max_output_tokens=60)]
    plain, streamed = harness.server.bodies()
    assert (plain["max_completion_tokens"], streamed["max_completion_tokens"]) == (50, 60)
    assert "max_tokens" not in plain | streamed


@pytest.mark.parametrize("reason", ["stop", "length"])
async def test_a_reply_says_why_it_ended(harness: Harness, reason: str) -> None:
    client = harness.client()
    whole = completion()
    whole.payload["choices"][0]["finish_reason"] = reason
    last = {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}
    harness.server.push(whole, stream(chunk("ok"), last, usage_chunk()))
    assert (await client.generate(MSG, purpose=Purpose.CHAT)).finish_reason == reason
    out = [c async for c in client.stream(MSG, purpose=Purpose.CHAT)]
    assert out[-1].response is not None
    assert out[-1].response.finish_reason == reason


async def test_only_chat_uses_the_chat_effort_and_timeout(harness: Harness) -> None:
    client = harness.client(llm_reasoning_effort="low", llm_chat_reasoning_effort="none")
    harness.server.push(completion("a"), completion("b"))
    await client.generate(MSG, purpose=Purpose.CHAT)
    await client.generate(MSG, purpose=Purpose.REVIEW)
    chat, review = harness.server.requests
    assert chat.body["reasoning_effort"] == "none"
    assert chat.headers["x-stainless-read-timeout"] == "30.0"
    assert review.body["reasoning_effort"] == "low"
    assert review.headers["x-stainless-read-timeout"] == "90.0"


async def test_unset_reasoning_effort_is_not_sent(harness: Harness) -> None:
    client = harness.client(llm_chat_reasoning_effort="")
    harness.server.push(completion())
    await client.generate(MSG, purpose=Purpose.CHAT)
    body = harness.server.requests[0].body
    assert "reasoning_effort" not in body
    assert "temperature" not in body


async def test_a_provider_s_own_options_go_with_every_call(harness: Harness) -> None:
    client = harness.client(llm_extra_body={"provider": {"only": ["one"]}})
    harness.server.push(completion(), stream(chunk("ok")))
    await client.generate(MSG, purpose=Purpose.REVIEW)
    [c async for c in client.stream(MSG, purpose=Purpose.CHAT)]
    assert [body["provider"] for body in harness.server.bodies()] == [{"only": ["one"]}] * 2


async def test_temperature_of_one_call_wins_over_the_setting(harness: Harness) -> None:
    client = harness.client(llm_temperature=0.7)
    harness.server.push(completion(), completion(), stream(chunk("ok")))
    await client.generate(MSG, purpose=Purpose.REVIEW, temperature=0)
    await client.generate(MSG, purpose=Purpose.REVIEW)
    [c async for c in client.stream(MSG, purpose=Purpose.CHAT)]
    assert [body["temperature"] for body in harness.server.bodies()] == [0.0, 0.7, 0.7]


# --- streaming ------------------------------------------------------------------------------


async def test_stream_accumulates_text_and_tools(harness: Harness) -> None:
    client = harness.client()
    start = {"index": 0, "id": "t1", "function": {"name": "get_", "arguments": '{"id":'}}
    end = {"index": 0, "function": {"name": "page", "arguments": '"x"}'}}
    harness.server.push(
        stream(chunk("Hel"), chunk("lo"), chunk(None, start), chunk(None, end), usage_chunk())
    )
    out = [c async for c in client.stream(MSG, purpose=Purpose.CHAT)]
    assert "".join(c.delta for c in out) == "Hello"
    final = out[-1].response
    assert final is not None
    assert final.text == "Hello"
    assert final.tool_calls == (ToolCall("t1", "get_page", {"id": "x"}),)
    assert (final.usage, final.model) == (Usage(5, 2), "fake-model")
    body = harness.server.requests[0].body
    assert (body["stream"], body["stream_options"]) == (True, {"include_usage": True})


async def test_a_streamed_signature_is_kept_and_sent_back(harness: Harness) -> None:
    client = harness.client()
    first = {
        "index": 0,
        "id": "a",
        "type": "function",
        "function": {"name": "f", "arguments": "{"},
        "extra_content": {"google": {"other": "kept"}},
    }
    second = {"index": 0, "function": {"arguments": "}"}, "extra_content": signature("s1")}
    other = {**call("b", "g", "{}", "s2"), "index": 1}
    harness.server.push(stream(chunk(None, first), chunk(None, second, other)), completion())
    out = [c async for c in client.stream(MSG, purpose=Purpose.AGENT)]
    final = out[-1].response
    assert final is not None
    assert [c.extra for c in final.tool_calls] == [
        {"extra_content": {"google": {"other": "kept", "thought_signature": "s1"}}},
        {"extra_content": signature("s2")},
    ]
    await client.generate([*MSG, Message("assistant", "", final.tool_calls)], purpose=Purpose.AGENT)


async def test_parallel_streamed_calls_without_an_index_stay_apart(harness: Harness) -> None:
    client = harness.client()
    first = call("call_A", "get_fee", '{"year":1}')
    second = call("call_B", "get_fee", '{"year":2}')
    del second["extra_content"]  # only the first of a parallel set is signed
    harness.server.push(stream(chunk(None, first), chunk(None, second)), completion("done"))
    out = [c async for c in client.stream(MSG, purpose=Purpose.AGENT)]
    final = out[-1].response
    assert final is not None
    assert final.tool_calls == (
        ToolCall("call_A", "get_fee", {"year": 1}, {"extra_content": signature("sig")}),
        ToolCall("call_B", "get_fee", {"year": 2}),
    )
    history = [*MSG, Message("assistant", "", final.tool_calls)]
    assert (await client.generate(history, purpose=Purpose.AGENT)).text == "done"


def _piece(arguments: str, name: str = "", **fields: Any) -> dict[str, Any]:
    return {**fields, "function": {"name": name, "arguments": arguments}}


@pytest.mark.parametrize(
    "pieces",
    [
        # a repeated index with different ids
        [_piece('{"n":1}', "f", index=0, id="a"), _piece('{"n":2}', "g", index=0, id="b")],
        # the OpenAI shape: later pieces carry only the index, and calls may interleave
        [
            _piece('{"n"', "f", index=0, id="a"),
            _piece('{"n"', "g", index=1, id="b"),
            _piece(":1}", index=0),
            _piece(":2}", index=1),
        ],
        # no index: a piece joins the call with its id, or else the latest one
        [
            _piece('{"n"', "f", id="a"),
            _piece(":1", id="a"),
            _piece("}"),
            _piece('{"n":', "g", id="b"),
            _piece("2}"),
        ],
    ],
)
def test_streamed_pieces_join_the_call_they_belong_to(pieces: list[dict[str, Any]]) -> None:
    assert join_tool_call_pieces(pieces) == (
        ToolCall("a", "f", {"n": 1}),
        ToolCall("b", "g", {"n": 2}),
    )


async def test_an_empty_stream_without_usage_records_the_estimate(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(stream({"choices": []}, {"choices": [{"index": 0}]}))
    (only,) = [c async for c in client.stream(MSG, purpose=Purpose.CHAT)]
    assert only.response is not None
    assert only.response.text == ""
    (record,) = _records(client)
    assert record.input_tokens == record.estimated_input_tokens > 0


async def test_opening_a_stream_is_retried(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(error(429, BUSY), stream(chunk("ok")))
    assert [c.delta async for c in client.stream(MSG, purpose=Purpose.CHAT)] == ["ok", ""]
    assert len(harness.server.requests) == 2


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (CUT, LLMCallError),
        ({"error": {"code": 429, "message": BUSY}}, LLMRateLimitError),
        ({"error": {"message": DAILY}}, LLMQuotaError),
    ],
)
async def test_a_stream_that_fails_midway_is_not_retried(
    harness: Harness, failure: Any, expected: type[LLMCallError]
) -> None:
    client = harness.client()
    harness.server.push(stream(chunk("Hel"), failure), stream(chunk("again")))
    seen: list[str] = []

    async def read() -> None:
        async for part in client.stream(MSG, purpose=Purpose.CHAT):
            seen.append(part.delta)

    with pytest.raises(expected) as caught:
        await read()
    assert type(caught.value) is expected
    assert seen == ["Hel"]
    assert len(harness.server.requests) == 1
    assert _records(client)[0].ok is False


async def test_closing_a_stream_early_closes_the_providers_stream(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(stream(chunk("a"), chunk("b")))
    closed: list[openai.AsyncStream[Any]] = []
    original = openai.AsyncStream.close

    async def close(self: openai.AsyncStream[Any]) -> None:
        closed.append(self)
        await original(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(openai.AsyncStream, "close", close)
        async with contextlib.aclosing(client.stream(MSG, purpose=Purpose.CHAT)) as reply:
            assert (await anext(reply)).delta == "a"
            assert closed == []
    assert len(closed) == 1
    assert closed[0].response.is_closed


# --- retries and keys -----------------------------------------------------------------------


async def test_retry_honors_hint_then_succeeds(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(error(429, "Please retry in 7.5s"), completion("hi"))
    resp = await client.generate(MSG, purpose=Purpose.REVIEW)
    assert resp.text == "hi"
    assert harness.slept == [7.5]
    assert resp.usage.input_tokens == 11


async def test_backoff_without_hint_then_gives_up(harness: Harness) -> None:
    client = harness.client(llm_max_retries=3)
    harness.server.push(*[error(429, BUSY)] * 4)
    with pytest.raises(LLMRateLimitError):
        await client.generate(MSG, purpose=Purpose.REVIEW)
    assert harness.slept == [1.0, 2.0, 4.0]


async def test_chat_retries_once_on_another_key_without_sleeping(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(error(429, "Please retry in 30s"), completion("hi"))
    assert (await client.generate(MSG, purpose=Purpose.CHAT)).text == "hi"
    assert sorted(harness.server.keys_used()) == KEYS

    harness.server.push(*[error(503, "down")] * 4)
    with pytest.raises(LLMCallError):
        await harness.client().generate(MSG, purpose=Purpose.CHAT)
    assert (harness.slept, len(harness.server.requests)) == ([], 4)


async def test_query_embeddings_fail_fast_and_repeats_skip_the_provider(
    harness: Harness,
) -> None:
    client = harness.client()
    harness.server.push(*[error(503, "down")] * 2)
    with pytest.raises(LLMCallError):
        await client.embed(["python"], task="query")
    assert (harness.slept, len(harness.server.requests)) == ([], 2)

    harness.server.push(embeddings(VEC))
    first = await client.embed(["Python  Pages"], task="query")
    assert await client.embed(["python pages"], task="query") == first
    assert len(harness.server.requests) == 3


async def test_searches_for_one_text_at_once_share_its_vector(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(embeddings(VEC))
    vectors = await asyncio.gather(*(client.embed(["python"], task="query") for _ in range(3)))
    assert vectors[0] == vectors[1] == vectors[2]
    assert len(harness.server.requests) == 1


async def test_other_errors_are_not_retried(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(error(400, "bad request"))
    with pytest.raises(LLMCallError) as caught:
        await client.generate(MSG, purpose=Purpose.CHAT)
    assert type(caught.value) is LLMCallError
    assert isinstance(caught.value.__cause__, openai.BadRequestError)
    assert (harness.slept, len(harness.server.requests)) == ([], 1)


async def test_a_timeout_has_its_own_error(harness: Harness) -> None:
    client = harness.client(llm_interactive_timeout_s=0.1)
    slow = completion()
    slow.delay_s = 30
    harness.server.push(slow, slow)
    with pytest.raises(LLMTimeoutError):
        await client.generate(MSG, purpose=Purpose.CHAT)
    assert len(harness.server.requests) == 2


async def test_daily_quota_moves_to_next_key_never_retries_same(harness: Harness) -> None:
    harness.server.push(error(429, DAILY), completion("from key two"))
    resp = await harness.client().generate(MSG, purpose=Purpose.CHAT)
    assert resp.text == "from key two"
    assert sorted(harness.server.keys_used()) == KEYS

    harness.server.push(error(429, DAILY), error(429, DAILY))  # both keys exhausted
    with pytest.raises(LLMQuotaError):
        await harness.client().generate(MSG, purpose=Purpose.REVIEW)
    assert (harness.slept, len(harness.server.requests)) == ([], 4)


@pytest.mark.parametrize(
    "rejected",
    [error(401, "no"), error(403, "no"), error(400, "API key not valid. Pass a valid API key.")],
)
async def test_rejected_keys_raise_auth_error(harness: Harness, rejected: Any) -> None:
    client = harness.client()
    harness.server.push(rejected, rejected)
    with pytest.raises(LLMAuthError):
        await client.generate(MSG, purpose=Purpose.REVIEW)
    assert sorted(harness.server.keys_used()) == KEYS
    assert harness.slept == []


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        (error(401, "no"), error(429, DAILY), LLMQuotaError),
        (error(429, DAILY), error(401, "no"), LLMAuthError),
    ],
)
async def test_the_last_keys_failure_decides_the_error(
    harness: Harness, first: Any, last: Any, expected: type[LLMCallError]
) -> None:
    client = harness.client()
    harness.server.push(first, last)
    with pytest.raises(expected):
        await client.generate(MSG, purpose=Purpose.REVIEW)


async def test_a_failed_key_rests_for_later_calls(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(error(401, "no"), *[completion()] * 6)
    for _ in range(6):
        await client.generate(MSG, purpose=Purpose.CHAT)
    bad, *rest = harness.server.keys_used()
    assert bad not in rest


async def test_no_key_reaches_a_log_or_an_error(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="lynx")
    client = harness.client()
    for replies, purpose in (
        ([error(401, f"Incorrect API key: {k}") for k in KEYS], Purpose.REVIEW),
        ([error(400, f"cannot use {' or '.join(KEYS)}")], Purpose.REVIEW),
        ([error(503, f"{KEYS[0]} {KEYS[1]}")] * 2, Purpose.CHAT),
    ):
        harness.server.push(*replies)
        with pytest.raises(LLMCallError) as caught:
            await client.generate(MSG, purpose=purpose)
        shown = "".join(traceback.format_exception(caught.value)) + repr(caught.value)
        assert not any(k in shown for k in KEYS), shown
    logged = "".join(JsonFormatter().format(r) for r in caplog.records)
    assert "llm.failed" in logged
    assert not any(k in logged + repr(client) + repr(client.settings) for k in KEYS)


# --- embeddings -----------------------------------------------------------------------------


async def test_embed_batches_normalizes_and_asks_voyage_in_its_own_terms(harness: Harness) -> None:
    client = harness.client(llm_embed_concurrency=1)
    harness.server.push(embeddings(VEC, VEC, tokens=9), embeddings(VEC, tokens=4))
    vecs = await client.embed(["a", "b", "c"], task="document")
    assert len(vecs) == 3
    assert vecs[0] == pytest.approx([0.6, 0.8, 0.0, 0.0])
    assert harness.server.requests[0].path == "/v1/embeddings"
    assert harness.server.bodies() == [
        {
            "model": "voyage-4-large",
            "input": batch,
            "input_type": "document",
            "output_dimension": 4,
            "encoding_format": "base64",
        }
        for batch in (["a", "b"], ["c"])
    ]
    assert [r.input_tokens for r in _records(client)] == [9, 4]


async def test_a_search_uses_the_query_model(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(embeddings(VEC))
    await client.embed(["a"], task="query")
    [body] = harness.server.bodies()
    assert (body["model"], body["input_type"]) == ("voyage-4-lite", "query")
    assert client.embed_id == "voyage-4-large/4"  # what the documents it is compared with have


async def test_embeddings_share_one_connection_and_do_not_wait_for_the_chat_pace(
    harness: Harness,
) -> None:
    opened = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal opened
        opened += 1
        body = json.dumps(embeddings(VEC).payload).encode()
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
                await reader.readexactly(int(head.split("content-length: ")[1].split("\r\n")[0]))
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % len(body) + body)
                await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = harness.client(llm_rpm=1, llm_embed_base_url=f"http://127.0.0.1:{port}/v1")
    async with asyncio.timeout(5):
        for i in range(8):  # more than one key, and more than the pacer lets through
            await client.embed([f"question {i}"], task="query")
    await client.aclose()
    server.close()
    assert opened == 1


async def test_an_embedding_key_that_is_refused_is_left_for_the_next(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(error(401, f"bad key {KEYS[0]}"), embeddings(VEC))
    await client.embed(["a"], task="document")
    assert sorted(harness.server.keys_used()) == KEYS  # which is first is chance


async def test_an_embedding_error_is_classified_and_holds_no_key(harness: Harness) -> None:
    client = harness.client(llm_embed_api_keys=[KEYS[0]], llm_max_retries=1)
    harness.server.push(*[error(429, f"slow down {KEYS[0]}", {"retry-after": "3"})] * 2)
    with pytest.raises(LLMRateLimitError) as caught:
        await client.embed(["a"], task="document")
    assert harness.slept == [3.0]
    assert KEYS[0] not in "".join(traceback.format_exception(caught.value))


async def test_vectors_are_ordered_by_index(harness: Harness) -> None:
    client = harness.client()
    reply = embeddings([0.0, 1.0], [1.0, 0.0])
    for item, index in zip(reply.payload["data"], (1, 0), strict=True):
        item["index"] = index
    harness.server.push(reply)
    assert await client.embed(["a", "b"], task="document") == [[1.0, 0.0], [0.0, 1.0]]


async def test_a_short_embedding_reply_is_an_error(harness: Harness) -> None:
    client = harness.client()
    harness.server.push(embeddings(VEC))
    with pytest.raises(LLMCallError):
        await client.embed(["a", "b"], task="document")


async def test_embeddings_go_to_their_own_provider_with_their_own_key(harness: Harness) -> None:
    with FakeOpenAI() as second:
        client = harness.client(
            llm_api_keys=[KEYS[0]],
            llm_embed_api_keys=["embed-key"],
            llm_embed_base_url=second.base_url,
        )
        harness.server.push(completion())
        second.push(embeddings(VEC))
        await client.generate(MSG, purpose=Purpose.CHAT)
        await client.embed(["a"], task="document")
        assert (harness.server.keys_used(), second.keys_used()) == ([KEYS[0]], ["embed-key"])


# --- classification -------------------------------------------------------------------------


async def _sdk_error(harness: Harness, reply: Any) -> BaseException:
    harness.server.push(reply)
    client = harness.client(llm_api_keys=[KEYS[0]], llm_max_retries=0)
    with pytest.raises(LLMCallError) as caught:
        await client.generate(MSG, purpose=Purpose.REVIEW)
    assert caught.value.__cause__ is not None
    return caught.value.__cause__


@pytest.mark.parametrize(
    ("status", "message", "headers", "kind", "hint"),
    [
        (429, "Too Many", {}, "rate_limit", None),
        (429, 'RESOURCE_EXHAUSTED "retryDelay": "12s"', {}, "rate_limit", 12.0),
        (429, "slow down", {"Retry-After": "4"}, "rate_limit", 4.0),
        (429, "slow down", {"Retry-After": "Wed, 01 Jan"}, "rate_limit", None),
        (429, DAILY, {}, "quota", None),
        (401, "no", {}, "auth", None),
        (400, "API_KEY_INVALID", {}, "auth", None),
        (500, "boom", {}, "server", None),
        (502, "bad gateway", {}, "server", None),
        (400, "limit is 429 tokens, 503 given", {}, "other", None),
    ],
)
async def test_classify_and_hint(
    harness: Harness,
    status: int,
    message: str,
    headers: dict[str, str],
    kind: str,
    hint: float | None,
) -> None:
    harness.server.push(*[error(status, message, headers)] * 4)
    client = harness.client(llm_api_keys=[KEYS[0]], llm_max_retries=0)
    with pytest.raises(LLMCallError) as caught:
        await client.generate(MSG, purpose=Purpose.REVIEW)
    exc = caught.value.__cause__
    assert exc is not None
    assert (classify_error(exc), retry_hint_s(exc)) == (kind, hint)


async def test_classify_an_object_error_body(harness: Harness) -> None:
    reply = error(429, BUSY)
    reply.payload = reply.payload[0]
    assert classify_error(await _sdk_error(harness, reply)) == "rate_limit"


@pytest.mark.parametrize(
    ("err", "kind"),
    [
        (TimeoutError("slow"), "timeout"),
        (Exception("HTTP 502 bad gateway"), "other"),
        (Exception("error 429"), "other"),
        (ValueError("nope"), "other"),
    ],
)
def test_classify_without_a_status(err: Exception, kind: str) -> None:
    assert classify_error(err) == kind
    assert retry_hint_s(err) is None


# --- a used-up paid quota -------------------------------------------------------------------

EXHAUSTED = "You exceeded your current quota, please check your plan and billing details."


@pytest.mark.parametrize(
    "body",
    [
        {
            "error": {
                "message": EXHAUSTED,
                "type": "insufficient_quota",
                "code": "insufficient_quota",
            }
        },
        {"error": {"message": EXHAUSTED, "type": "insufficient_quota"}},
        {"error": {"message": EXHAUSTED, "code": "insufficient_quota"}},
        [{"error": {"message": EXHAUSTED, "code": "insufficient_quota"}}],
    ],
    ids=["both", "type", "code", "in-a-list"],
)
async def test_a_429_for_a_used_up_quota_is_not_a_rate_limit(harness: Harness, body: Any) -> None:
    reply = error(429, EXHAUSTED)
    reply.payload = body
    harness.server.push(reply)
    client = harness.client(llm_api_keys=[KEYS[0]])
    with pytest.raises(LLMQuotaError) as caught:
        await client.generate(MSG, purpose=Purpose.REVIEW)
    assert caught.value.__cause__ is not None
    assert classify_error(caught.value.__cause__) == "quota"
    assert harness.slept == []  # waiting would not bring the quota back


async def test_payment_required_is_a_used_up_quota(harness: Harness) -> None:
    assert classify_error(await _sdk_error(harness, error(402, "Add credits"))) == "quota"


async def test_another_429_stays_a_rate_limit(harness: Harness) -> None:
    reply = error(429, "slow down")
    reply.payload = {"error": {"message": "slow down", "type": "requests", "code": "rate_limit"}}
    assert classify_error(await _sdk_error(harness, reply)) == "rate_limit"


@pytest.mark.parametrize(
    "failure",
    [
        {"message": EXHAUSTED, "type": "insufficient_quota", "code": "insufficient_quota"},
        {"message": "Add credits", "code": 402},
    ],
    ids=["insufficient_quota", "402"],
)
async def test_a_quota_that_runs_out_inside_a_stream(
    harness: Harness, failure: dict[str, Any]
) -> None:
    harness.server.push(stream(chunk("He"), {"error": failure}))
    client = harness.client(llm_api_keys=[KEYS[0]])
    with pytest.raises(LLMQuotaError):
        [c async for c in client.stream(MSG, purpose=Purpose.CHAT)]


HTML = "<html><body>Sign in to the proxy</body></html>"


@pytest.mark.parametrize("content_type", ["text/html", "application/json"])
@pytest.mark.parametrize("method", ["generate", "stream", "embed"])
async def test_a_reply_that_is_not_from_a_model_api(
    server: FakeOpenAI, harness: Harness, method: str, content_type: str
) -> None:
    server.push(page(HTML, content_type))
    client = harness.client()

    async def use() -> None:
        if method == "generate":
            await client.generate(MSG, purpose=Purpose.CHAT)
        elif method == "stream":
            [c async for c in client.stream(MSG, purpose=Purpose.CHAT)]
        else:
            await client.embed(["a"], task="document")

    with pytest.raises(LLMCallError, match="LLM_BASE_URL") as raised:
        await use()
    assert "proxy" not in "".join(traceback.format_exception(raised.value))
    assert len(server.requests) == 1
    assert [r.ok for r in _records(client)] == [False]


async def test_a_refused_connection_is_a_server_error_and_is_retried(harness: Harness) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    client = harness.client(llm_base_url=f"http://127.0.0.1:{port}/v1/", llm_max_retries=1)
    with pytest.raises(LLMCallError, match=r"\(server\)"):
        await client.generate(MSG, purpose=Purpose.AGENT)
    assert harness.slept == [1.0]


@pytest.mark.parametrize(
    ("error_type", "reported"),
    [
        (ConnectionAbortedError, False),
        (ConnectionResetError, False),
        (BrokenPipeError, False),
        (ValueError, True),
    ],
)
def test_fake_server_reports_only_unexpected_errors(
    server: FakeOpenAI,
    capsys: pytest.CaptureFixture[str],
    error_type: type[Exception],
    reported: bool,
) -> None:
    try:
        raise error_type("while answering")
    except Exception:
        server.httpd.handle_error(None, ("127.0.0.1", 1))
    assert ("Exception occurred" in capsys.readouterr().err) is reported
