"""Slot mode: every key and model at its own pace, on a clock that only sleeping moves."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest

from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import (
    LLMAuthError,
    LLMCallError,
    LLMDisabledError,
    LLMQuotaError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from lynxlib.llm import LLMSettings, MemoryUsageSink, Message, Purpose
from lynxlib.llm.client import OpenAIClient
from lynxlib.llm.slots import next_reset

MSG = [Message("user", "hello")]
DAILY = "Quota exceeded. quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"
KEYS = ["secret-a", "secret-b", "secret-c"]
ZONE = "America/Los_Angeles"


def refusal(status: int, message: str) -> openai.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "http://test/"))
    kinds = {404: openai.NotFoundError, 429: openai.RateLimitError}
    return kinds.get(status, openai.APIStatusError)(message, response=response, body=None)


class World:
    """A provider and a clock. `answer(key, model)` may return an error to raise."""

    def __init__(self, answer: Callable[[str, str], Exception | None] | None = None) -> None:
        self.clock = FixedClock(datetime(2026, 12, 23, 12, tzinfo=UTC))
        self.start = self.clock.now()
        self.answer = answer or (lambda _key, _model: None)
        self.calls: list[tuple[str, str, float]] = []
        self.sink = MemoryUsageSink()
        self.waiting: list[float] = []

    @property
    def elapsed(self) -> float:
        return (self.clock.now() - self.start).total_seconds()

    async def sleep(self, seconds: float) -> None:
        """Sleepers wake in order of time, as they would."""
        until = self.elapsed + seconds
        self.waiting.append(until)
        while self.elapsed < until - 1e-5:
            await asyncio.sleep(0)
            if self.elapsed < until - 1e-5 and min(self.waiting) == until:
                self.clock.advance(seconds=until - self.elapsed)
        self.waiting.remove(until)

    def sdk(self, key: str, _base_url: str) -> Any:
        async def create(**request: Any) -> Any:
            self.calls.append((key, request["model"], round(self.elapsed, 3)))
            await asyncio.sleep(0)
            if error := self.answer(key, request["model"]):
                raise error
            message = SimpleNamespace(content="ok", tool_calls=None)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=message, finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2),
                model=request["model"],
            )

        async def close() -> None: ...

        completions = SimpleNamespace(create=create)
        return SimpleNamespace(chat=SimpleNamespace(completions=completions), close=close)

    def client(self, **over: Any) -> OpenAIClient:
        values = {"llm_enabled": True, "llm_api_keys": KEYS, "llm_key_rpm": 10, **over}
        return OpenAIClient(
            LLMSettings(_env_file=None, **values),
            sink=self.sink,
            clock=self.clock,
            client_factory=self.sdk,
            sleep=self.sleep,
        )

    def keys(self) -> list[str]:
        return [key for key, _, _ in self.calls]

    def times(self) -> list[float]:
        return [at for _, _, at in self.calls]


async def ask(client: OpenAIClient, purpose: Purpose = Purpose.AGENT) -> str:
    return (await client.generate(MSG, purpose=purpose)).text


async def many(client: OpenAIClient, count: int) -> None:
    await asyncio.gather(*(ask(client) for _ in range(count)))


def test_slot_mode_is_off_unless_asked_for() -> None:
    assert World().client(llm_key_rpm=0)._slots is None
    for over in ({"llm_key_rpm": 1}, {"llm_key_tpm": 1}, {"llm_models": ["one"]}):
        assert World().client(**{"llm_key_rpm": 0, **over})._slots is not None


def test_model_names_and_time_zone_are_checked() -> None:
    settings = LLMSettings(_env_file=None, llm_models="gemini/one, two,one")
    assert settings.llm_models == ["one", "two"]
    with pytest.raises(ValueError, match="unknown time zone"):
        LLMSettings(_env_file=None, llm_quota_reset_tz="Mars/Base")


async def test_keys_run_side_by_side_each_at_its_own_pace() -> None:
    world = World()
    await many(world.client(), 9)
    assert sorted(world.keys()) == sorted(KEYS * 3)
    for key in KEYS:
        assert [at for k, _, at in world.calls if k == key] == [0, 6, 12]
    assert len(world.sink.records) == 9


async def test_input_tokens_are_paced_too() -> None:
    world = World()
    client = world.client(llm_api_keys=["only"], llm_key_tpm=1000)
    long = [Message("user", "x" * 1488)]  # 496 tokens and 4 for the message: half a minute
    for _ in range(3):
        await client.generate(long, purpose=Purpose.AGENT)
    assert world.times() == [0, 30, 60]


async def test_every_model_gives_each_key_another_slot() -> None:
    world = World()
    await many(world.client(llm_models=["gemini/one", "two", "one"]), 6)
    assert {(k, m) for k, m, _ in world.calls} == {(k, m) for k in KEYS for m in ("one", "two")}
    assert world.elapsed == 0


async def test_a_spent_key_rests_until_the_quota_starts_again() -> None:
    world = World(lambda key, _model: refusal(429, DAILY) if key == "secret-a" else None)
    client = world.client()
    await many(client, 9)
    assert world.keys().count("secret-a") == 1
    world.answer = lambda _key, _model: None
    world.clock.set(datetime(2026, 12, 24, 8, 0, tzinfo=UTC))  # 00:00 in Los Angeles
    await many(client, 3)
    assert world.keys().count("secret-a") == 2


async def test_all_keys_spent_stops_without_another_call() -> None:
    world = World(lambda _key, _model: refusal(429, DAILY))
    client = world.client()
    for _ in range(2):
        with pytest.raises(LLMQuotaError, match="until 2026-12-24 00:00 PST"):
            await ask(client)
    assert sorted(world.keys()) == KEYS


@pytest.mark.parametrize(
    ("now", "reset"),
    [
        (datetime(2026, 12, 23, 7, 59, tzinfo=UTC), datetime(2026, 12, 23, 8, tzinfo=UTC)),
        (datetime(2026, 12, 23, 8, 0, tzinfo=UTC), datetime(2026, 12, 24, 8, tzinfo=UTC)),
        (datetime(2026, 7, 1, 8, 0, tzinfo=UTC), datetime(2026, 7, 2, 7, tzinfo=UTC)),  # summer
    ],
)
def test_next_reset(now: datetime, reset: datetime) -> None:
    assert next_reset(now, ZONE) == reset


async def test_a_rate_limit_rests_the_key_for_as_long_as_asked() -> None:
    errors = [refusal(429, "Too many requests. Please retry in 42.5s.")]
    world = World(lambda _key, _model: errors.pop() if errors else None)
    await ask(world.client(llm_api_keys=["only"]))
    assert world.times() == [0, 42.5]


async def test_rate_limits_without_an_end_put_the_key_out_for_the_day() -> None:
    world = World(lambda _key, _model: refusal(429, "Resource has been exhausted"))
    with pytest.raises(LLMQuotaError):
        await ask(world.client(llm_api_keys=["only"]))
    assert [b - a for a, b in pairwise(world.times())] == [5, 10, 20, 40, 80]


async def test_calls_refused_together_count_once() -> None:
    world = World(lambda _k, _m: refusal(429, "slow down") if world.elapsed < 5 else None)
    client = world.client(llm_api_keys=["only"], llm_key_rpm=600)
    await many(client, 12)
    assert client._slots is not None
    (slot,) = client._slots.slots
    assert (slot.strikes, slot.spent) == (0, False)


async def test_a_refused_key_is_dropped_for_every_model() -> None:
    world = World(lambda key, _m: refusal(401, "bad key secret-a") if key == "secret-a" else None)
    await many(world.client(llm_models=["one", "two"]), 8)
    assert world.keys().count("secret-a") <= 2


async def test_no_key_left_raises_the_refusal_without_the_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World(lambda key, _model: refusal(403, f"API key {key} is not allowed"))
    client = world.client()
    with caplog.at_level(logging.DEBUG), pytest.raises(LLMAuthError) as caught:
        await ask(client)
    assert client._slots is not None
    seen = f"{caught.value!r} {caught.value.__cause__!r} {client._slots.slots!r}"
    seen += " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "secret-" not in seen


async def test_a_model_that_does_not_exist_leaves_the_others() -> None:
    world = World(lambda _key, model: refusal(404, "no such model") if model == "old" else None)
    await many(world.client(llm_models=["old", "new"], llm_api_keys=["secret-x"]), 3)
    assert [m for _, m, _ in world.calls].count("old") == 1


async def test_a_server_error_goes_to_another_key() -> None:
    errors = [refusal(503, "high demand")]
    world = World(lambda _key, _model: errors.pop() if errors else None)
    await ask(world.client())
    assert len(set(world.keys())) == 2


async def test_server_errors_and_timeouts_end_after_the_retries() -> None:
    world = World(lambda _key, _model: refusal(500, "oops"))
    with pytest.raises(LLMCallError):
        await ask(world.client(llm_api_keys=["only"], llm_key_rpm=600))
    assert [b - a for a, b in pairwise(world.times())] == [2, 4, 8]
    world = World(lambda _key, _model: TimeoutError())
    with pytest.raises(LLMTimeoutError):
        await ask(world.client())
    assert len(world.calls) == 4


async def test_a_waiting_person_gets_one_retry() -> None:
    for error in (refusal(500, "oops"), refusal(429, "slow down")):
        world = World(lambda _key, _model, error=error: error)
        with pytest.raises(LLMCallError):
            await ask(world.client(), Purpose.CHAT)
        assert len(world.calls) == 2
        assert world.elapsed == 0


async def test_a_waiting_person_is_not_kept_for_a_resting_key() -> None:
    world = World(lambda _key, _model: refusal(429, "Please retry in 600s."))
    client = world.client(llm_api_keys=["only"])
    for _ in range(2):
        with pytest.raises(LLMRateLimitError):
            await ask(client, Purpose.CHAT)
    assert (len(world.calls), world.elapsed) == (1, 0)


async def test_a_waiting_person_does_not_wait_for_the_pace() -> None:
    world = World()
    client = world.client(llm_api_keys=["only"])
    for _ in range(3):
        await ask(client, Purpose.CHAT)
    assert world.elapsed == 0
    await ask(client)  # the quota they used is still counted for the others
    assert world.times() == [0, 0, 0, 18]


async def test_waiting_people_are_spread_over_the_keys() -> None:
    world = World()
    client = world.client()
    for _ in range(6):
        await ask(client, Purpose.CHAT)
    assert sorted(world.keys()) == sorted(KEYS * 2)


async def test_a_waiting_person_is_always_answered_by_the_main_model() -> None:
    world = World()
    client = world.client(llm_model="main", llm_models=["one", "two"])
    for _ in range(6):
        await ask(client, Purpose.CHAT)
    assert {m for _, m, _ in world.calls} == {"main"}
    world.calls.clear()
    await many(client, 9)
    assert {m for _, m, _ in world.calls} == {"one", "two"}


async def test_streams_use_the_slots() -> None:
    world = World(lambda _key, _model: refusal(429, DAILY))
    with pytest.raises(LLMQuotaError):
        async for _ in world.client().stream(MSG, purpose=Purpose.AGENT):
            pass
    assert sorted(world.keys()) == KEYS


async def test_a_bad_request_is_not_tried_again() -> None:
    world = World(lambda _key, _model: refusal(400, "schema too large"))
    with pytest.raises(LLMCallError):
        await ask(world.client())
    assert len(world.calls) == 1


async def test_switched_off_or_without_keys_nothing_is_called() -> None:
    world = World()
    for over in ({"llm_enabled": False}, {"llm_api_keys": []}):
        with pytest.raises(LLMDisabledError):
            await ask(world.client(**over))
    assert world.calls == []
    await world.client().aclose()


ALT: dict[str, Any] = {
    "llm_alt_api_keys": ["other"],
    "llm_alt_base_url": "http://other.test/",
    "llm_alt_models": ["big"],
    "llm_alt_key_rpm": 30,
}


async def test_a_second_provider_joins_in_at_its_own_pace() -> None:
    world = World()
    await many(world.client(llm_api_keys=["only"], **ALT), 6)
    assert [(at, model) for key, model, at in world.calls if key == "other"] == [
        (0, "big"), (2, "big"), (4, "big"), (6, "big"),
    ]  # fmt: skip
    assert [at for key, _, at in world.calls if key == "only"] == [0, 6]


async def test_each_provider_gets_its_own_keys_and_extras() -> None:
    seen: list[tuple[str, str, Any, Any]] = []
    world = World()

    def sdk(key: str, url: str) -> Any:
        client = world.sdk(key, url)
        create = client.chat.completions.create

        async def watched(**request: Any) -> Any:
            seen.append((key, url, request.get("reasoning_effort"), request.get("extra_body")))
            return await create(**request)

        client.chat.completions.create = watched
        return client

    client = world.client(
        llm_api_keys=["only"], llm_base_url="http://main.test/", llm_alt_extra_body={"a": 1}, **ALT
    )
    client._client_factory = sdk
    await many(client, 2)
    assert sorted(seen, key=lambda x: x[0]) == [
        ("only", "http://main.test/", "low", None),
        ("other", "http://other.test/", None, {"a": 1}),
    ]


async def test_chat_never_goes_to_the_second_provider() -> None:
    world = World()
    client = world.client(llm_api_keys=["only"], **ALT)
    for _ in range(3):
        await ask(client, Purpose.CHAT)
    assert world.keys() == ["only"] * 3


async def test_either_provider_can_be_taken_away() -> None:
    world = World()
    alone = world.client(llm_api_keys=[], **ALT)
    await ask(alone)
    assert world.keys() == ["other"]
    with pytest.raises(LLMDisabledError):
        await ask(alone, Purpose.CHAT)
    with pytest.raises(ValueError, match="LLM_ALT_BASE_URL"):
        LLMSettings(_env_file=None, llm_alt_api_keys="other")


async def test_when_one_provider_is_out_of_quota_the_other_goes_on() -> None:
    gone = refusal(429, "Quota exceeded for quota metric 'requests per day'")
    world = World(lambda key, _model: gone if key == "only" else None)
    await many(world.client(llm_api_keys=["only"], **ALT), 4)
    assert world.keys().count("other") == 4
