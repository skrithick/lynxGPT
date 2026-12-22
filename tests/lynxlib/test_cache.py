"""Cache: namespaced JSON values, local entries, counters, rate limits, fail-open behaviour."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fakeredis import FakeServer, aioredis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

from lynxlib.cache import Cache, CacheSettings, cache
from lynxlib.core.errors import ConfigError


def fake_cache(server: Any = None, **kw: Any) -> Cache:
    return Cache(aioredis.FakeRedis(server=server, decode_responses=True), **kw)


class Broken:
    """A Redis client whose every call fails, like a stopped server."""

    def __getattr__(self, name: str) -> Any:
        async def fail(*a: Any, **k: Any) -> Any:
            raise RedisConnectionError("connection refused")

        return fail

    def pipeline(self, **_: Any) -> Any:
        raise RedisConnectionError("connection refused")


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the cache's wall clock still, so no run straddles a rate-limit window."""
    monkeypatch.setattr(cache, "time", SimpleNamespace(time=lambda: 6000.0))


def up(c: Cache) -> bool:
    return c.available  # a function, so mypy doesn't narrow the property between calls


async def test_disabled_is_a_quiet_no_op() -> None:
    c = Cache.disabled()
    assert not c.configured and not c.available
    await c.set_json(c.key("a"), {"x": 1}, 60)
    assert await c.get_json(c.key("a")) is None
    assert await c.ping() is False
    await c.close()


async def test_json_roundtrip_delete_and_prefix() -> None:
    c = fake_cache(prefix="app")
    key = c.key("cache", "q1")
    assert key == "app:cache:q1"
    await c.set_json(key, {"answer": "ok", "n": [1, 2]}, 60)
    assert await c.get_json(key) == {"answer": "ok", "n": [1, 2]}
    assert await c.ping() is True
    await c.delete(key)
    assert await c.get_json(key) is None
    await c.set_json(key, 1, 0)  # ttl 0 means: don't cache
    assert await c.get_json(key) is None


@pytest.mark.usefixtures("frozen_clock")
async def test_rate_limit_is_shared_between_processes() -> None:
    server = FakeServer()
    a, b = fake_cache(server), fake_cache(server)
    assert (await a.hit("login", "u1", 3, 60))[0]
    assert (await b.hit("login", "u1", 3, 60))[0]
    assert (await a.hit("login", "u1", 3, 60))[0]
    allowed, retry_after = await b.hit("login", "u1", 3, 60)
    assert not allowed and 1 <= retry_after <= 60
    assert (await a.hit("login", "someone-else", 3, 60))[0]
    assert (await a.counters())["rate_limited:login"] == 1
    assert (await a.hit("off", "u1", 0, 60)) == (True, 0)  # limit 0 = disabled


@pytest.mark.usefixtures("frozen_clock")
@pytest.mark.parametrize("make", [Cache.disabled, fake_cache])
async def test_used_reads_a_window_without_adding_to_it(make: Any) -> None:
    c = make()
    assert (await c.used("fail", "u", 60))[0] == 0
    await c.hit("fail", "u", 5, 60)
    assert [(await c.used("fail", "u", 60))[0] for _ in range(2)] == [1, 1]
    assert await c.used("fail", "u", 0) == (0, 0)


@pytest.mark.usefixtures("frozen_clock")
async def test_rate_limit_without_redis_still_limits() -> None:
    c = Cache.disabled()
    results = [(await c.hit("login", "x", 2, 60))[0] for _ in range(3)]
    assert results == [True, True, False]
    assert c.local_stats["rate_limited:login"] == 1
    assert await c.counters() == {"rate_limited:login": 1}


async def test_pruning_keeps_the_limits_that_still_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [6000.0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(cache, "_LOCAL_LIMIT_CAP", 5)
    c = Cache.disabled()
    assert (await c.hit("signup", "u", 1, 3600))[0]
    for i in range(10):  # a flood in a shorter window, past the cap
        await c.hit("search", f"ip{i}", 1, 60)
    assert not (await c.hit("signup", "u", 1, 3600))[0]
    assert (await c.used("signup", "u", 3600))[0] == 2
    now[0] += 60  # the flood's window has ended: its counters go
    await c.hit("search", "later", 1, 60)
    assert len(c._local_hits) == 2


@pytest.mark.usefixtures("frozen_clock")
async def test_fail_open_backs_off_and_recovers() -> None:
    now = [0.0]
    c = Cache(Broken(), retry_s=3600, monotonic=lambda: now[0])
    assert up(c)
    assert await c.get_json("k") is None  # error -> miss, never an exception
    assert not up(c)
    # rate limiting falls back to the in-process counter while Redis is down
    assert [(await c.hit("b", "i", 1, 60))[0] for _ in range(2)] == [True, False]
    assert c.local_stats["redis_errors"] == 1  # backed off: one error, not one per call

    c._r = aioredis.FakeRedis(decode_responses=True)  # server comes back
    now[0] = 3599
    assert not up(c)
    now[0] = 3600
    assert up(c) and await c.ping()


async def test_unexpected_errors_still_raise() -> None:
    c = fake_cache()

    async def bug() -> None:
        raise ValueError("a real bug")

    with pytest.raises(ValueError, match="real bug"):
        await c._call("x", bug)


def test_from_settings_without_url_is_disabled() -> None:
    assert not Cache.from_settings(CacheSettings(_env_file=None)).configured
    url = "redis://localhost:6379/0"
    assert Cache.from_settings(CacheSettings(_env_file=None, redis_url=url)).configured


def test_from_settings_passes_the_tuning_through() -> None:
    settings = CacheSettings(
        _env_file=None, redis_prefix="app", redis_retry_s=7.0, cache_local_max=3
    )
    c = Cache.from_settings(settings)
    assert (c.prefix, c.retry_s, c.local_max) == ("app", 7.0, 3)


def test_unreadable_url_is_reported_without_the_password() -> None:
    # An unencoded "/" cuts the address short, and redis-py's own error quotes what is left.
    settings = CacheSettings(_env_file=None, redis_url="redis://u:s3cret/x@localhost:6379/0")
    with pytest.raises(ConfigError, match="REDIS_URL") as caught:
        Cache.from_settings(settings)
    assert caught.value.__suppress_context__ and "s3cret" not in str(caught.value)


async def test_command_error_is_not_an_outage() -> None:
    c = fake_cache()

    async def refused() -> None:
        raise ResponseError("unknown command")

    assert await c._call("x", refused, default="d") == "d"
    assert up(c)  # no back-off for a refused command


async def test_local_entries_work_without_redis_and_expire() -> None:
    now = [0.0]
    c = Cache.disabled()
    c._mono = lambda: now[0]
    await c.set_json("a", {"x": 1}, 10, local=True)
    await c.set_json("b", 2, 10)
    assert await c.get_json("a") == {"x": 1} and await c.get_json("b") is None
    now[0] = 11
    assert await c.get_json("a") is None


async def test_local_entries_are_bounded() -> None:
    c = Cache(local_max=2)
    for k in "abc":
        await c.set_json(k, k, 60, local=True)
    assert [await c.get_json(k) for k in "abc"] == [None, "b", "c"]


async def test_reading_a_local_entry_keeps_it_longest() -> None:
    c = Cache(local_max=2)
    await c.set_json("a", 1, 60, local=True)
    await c.set_json("b", 2, 60, local=True)
    await c.get_json("a")
    await c.set_json("c", 3, 60, local=True)
    assert [await c.get_json(k) for k in "abc"] == [1, None, 3]


async def test_local_values_are_not_shared_objects() -> None:
    c = Cache.disabled()
    value = {"n": [1]}
    await c.set_json("a", value, 60, local=True)
    value["n"].append(2)
    (await c.get_json("a"))["n"].append(3)
    assert await c.get_json("a") == {"n": [1]}


async def test_shared_write_and_delete_drop_the_local_entry() -> None:
    c = Cache.disabled()
    await c.set_json("a", 1, 60, local=True)
    await c.set_json("a", 2, 60)
    await c.set_json("b", 1, 60, local=True)
    await c.set_json("b", 2, 0, local=True)  # ttl 0 stores nothing
    assert [await c.get_json("a"), await c.get_json("b")] == [None, 1]
    await c.delete("b")
    assert await c.get_json("b") is None


@pytest.mark.parametrize("ttl_s", [0, -1])
async def test_shared_write_that_stores_nothing_still_drops_the_local_entry(ttl_s: int) -> None:
    c = Cache.disabled()
    await c.set_json("a", 1, 60, local=True)
    await c.set_json("a", 2, ttl_s)
    assert await c.get_json("a") is None


async def test_redis_decides_while_it_answers() -> None:
    server = FakeServer()
    a, b = fake_cache(server), fake_cache(server)
    await a.set_json("k", "old", 60, local=True)
    await b.set_json("k", "new", 60)
    assert await a.get_json("k") == "new"
    await b.delete("k")
    assert await a.get_json("k") is None  # a miss in Redis is a miss
    a._r = Broken()  # fails during this very read
    assert await a.get_json("k") == "old"


async def test_delete_removes_the_local_entry_while_redis_is_up() -> None:
    c = fake_cache()
    await c.set_json("k", 1, 60, local=True)
    await c.delete("k")
    c._r = Broken()
    assert await c.get_json("k") is None


async def test_unreachable_redis_is_tried_once_then_left_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    url = "redis://user:s3cret@127.0.0.1:1/0"
    c = Cache.from_settings(CacheSettings(_env_file=None, redis_url=url))
    await c.set_json("a", 1, 10, local=True)
    assert await c.get_json("a") == 1 and not c.available
    assert (await c.hit("b", "u", 5, 60))[0]
    assert c.local_stats["redis_errors"] == 1
    await c.close()
    logged = [f"{r.getMessage()} {getattr(r, 'lynx', '')}" for r in caplog.records]
    assert any("cache.down" in line for line in logged)
    assert not any("s3cret" in line for line in logged)
