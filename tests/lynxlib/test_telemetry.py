from __future__ import annotations

import json
import logging
import sys
import types
from datetime import UTC, datetime
from typing import Any

import pytest

from lynxlib.core.errors import LLMAuthError, LLMQuotaError, LLMRateLimitError, TooManyRequests
from lynxlib.core.failures import Failure, classify
from lynxlib.core.log import JsonFormatter, bind, get_logger
from lynxlib.fetch.client import BlockedError, HttpError, UnreachableError
from lynxlib.llm.types import Purpose, UsageRecord
from lynxlib.llm.usage import MemoryUsageSink
from lynxlib.telemetry import (
    FAILURE_EVENT,
    MODEL_EVENT,
    MemoryTelemetry,
    NewRelicTelemetry,
    NoTelemetry,
    TelemetrySettings,
    TelemetryUsageSink,
    build_telemetry,
    unwatch_failures,
    watch_failures,
)


def named(name: str, base: type[BaseException] = Exception, **attrs: Any) -> type[BaseException]:
    """An exception class with a client library's name, without importing that library."""
    return type(name, (base,), attrs)


class Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def http(code: int, text: str = "error") -> BaseException:
    exc = named("HTTPStatusError")(text)
    exc.response = Response(code)  # type: ignore[attr-defined]
    return exc


@pytest.mark.parametrize(
    ("exc", "service", "kind"),
    [
        (named("ReadTimeout")("slow"), "site", Failure.TIMEOUT),
        (TimeoutError(), None, Failure.TIMEOUT),
        (named("ConnectError")("refused"), "site", Failure.NETWORK),
        (named("ProxyError")("refused"), "site", Failure.NETWORK),
        (ConnectionResetError(), None, Failure.NETWORK),
        (http(429), "site", Failure.RATE_LIMITED),
        (http(429, "quota exceeded for requests per day"), "model", Failure.QUOTA_EXCEEDED),
        (http(403), "site", Failure.BLOCKED),
        (http(403), "model", Failure.AUTH_FAILED),
        (http(404), "site", Failure.NOT_FOUND),
        (http(503), "site", Failure.UPSTREAM_ERROR),
        (named("RateLimitError")("too many requests per minute"), "model", Failure.RATE_LIMITED),
        (named("AuthenticationError")("bad key"), "model", Failure.AUTH_FAILED),
        (named("JSONDecodeError", ValueError)("bad"), "model", Failure.BAD_OUTPUT),
        (named("OperationalError")("server closed the connection"), "db", Failure.DB_ERROR),
        (TimeoutError(), "db", Failure.DB_ERROR),
        (named("ConnectionError")("down"), "cache", Failure.CACHE_DOWN),
        (named("ClientError")("NoSuchBucket"), "storage", Failure.STORAGE_ERROR),
        (LLMAuthError("rejected"), "model", Failure.AUTH_FAILED),
        (LLMQuotaError("spent"), "model", Failure.QUOTA_EXCEEDED),
        (LLMRateLimitError("slow down"), "model", Failure.RATE_LIMITED),
        (TooManyRequests("slow down", retry_after=5), "api", Failure.RATE_LIMITED),
        (BlockedError("refused", 403), "site", Failure.BLOCKED),
        (BlockedError("slow down", 429), None, Failure.RATE_LIMITED),
        (HttpError("gone", 404), "site", Failure.NOT_FOUND),
        (UnreachableError("HTTP 503", 503), None, Failure.UPSTREAM_ERROR),
        (UnreachableError("ConnectError: refused"), None, Failure.NETWORK),
        (named("Odd", error_type="site_changed")("0 items"), "site", Failure.SITE_CHANGED),
        (ValueError("oops"), None, Failure.UNKNOWN),
        (None, None, Failure.UNKNOWN),
    ],
)
def test_classify(exc: BaseException | None, service: str | None, kind: Failure) -> None:
    assert classify(exc, service) is kind


@pytest.fixture
def lines() -> Any:
    """The JSON lines of the library's loggers, as they would be written."""
    out: list[dict[str, Any]] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            out.append(json.loads(JsonFormatter().format(record)))

    lg = logging.getLogger("lynx")
    handler, level = Keep(), lg.level
    lg.addHandler(handler)
    lg.setLevel(logging.DEBUG)
    yield out
    lg.removeHandler(handler)
    lg.setLevel(level)


def test_a_failure_is_logged_with_its_kind(lines: list[dict[str, Any]]) -> None:
    kind = get_logger("sample").failure(
        "item.fetch_failed",
        "Could not fetch an item",
        named("ReadTimeout")("slow"),
        service="site",
        source="example",
        api_key="sk-1",
    )
    assert kind is Failure.TIMEOUT
    line = lines[-1]
    assert (line["level"], line["event"], line["error_type"]) == (
        "error",
        "item.fetch_failed",
        "timeout",
    )
    assert line["service"] == "site" and line["source"] == "example"
    assert line["api_key"] == "***"
    assert "ReadTimeout" in line["error"]


def test_a_failure_without_an_exception_takes_the_given_kind(lines: list[dict[str, Any]]) -> None:
    get_logger("sample").failure(
        "item.empty", "The page had no items", kind=Failure.SITE_CHANGED, recovered=True
    )
    assert (lines[-1]["level"], lines[-1]["error_type"]) == ("warning", "site_changed")
    assert "service" not in lines[-1] and "error" not in lines[-1]


def test_failures_and_errors_become_events_and_other_lines_do_not() -> None:
    telemetry = MemoryTelemetry()
    lg = logging.getLogger("lynx")
    level = lg.level
    lg.setLevel(logging.DEBUG)
    handler = watch_failures(telemetry)
    try:
        log = get_logger("sample")
        with bind(run_id=7):
            log.failure("item.fetch_failed", "Failed", http(503), service="site", token="t")
        log.failure("item.retry", "Retried", http(429), service="site", recovered=True)
        log.error("item.broke", "Broke without a kind")
        log.warning("item.slow", "Slow, not a failure")
        log.info("item.done", "Done")
    finally:
        unwatch_failures(handler)
        lg.setLevel(level)
    sent = telemetry.named(FAILURE_EVENT)
    assert [e["error_type"] for e in sent] == ["upstream_error", "rate_limited", "unknown"]
    first = sent[0]
    assert first["run_id"] == 7 and first["service"] == "site" and first["token"] == "***"
    assert (first["component"], first["event"], first["level"]) == (
        "sample",
        "item.fetch_failed",
        "error",
    )
    assert "error" not in first  # the full error text stays in the log
    assert sent[1]["level"] == "warning"


def test_after_unwatching_nothing_is_sent() -> None:
    telemetry = MemoryTelemetry()
    unwatch_failures(watch_failures(telemetry))
    get_logger("sample").failure("item.x", "Failed", kind=Failure.NETWORK)
    assert telemetry.events == []


async def test_model_calls_are_passed_on_and_sent() -> None:
    inner, telemetry = MemoryUsageSink(), MemoryTelemetry()
    rec = UsageRecord(
        purpose=next(iter(Purpose)),
        model="m",
        input_tokens=10,
        output_tokens=2,
        estimated_input_tokens=9,
        budget=100,
        ok=True,
        at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    await TelemetryUsageSink(inner, telemetry).record(rec)
    assert inner.records == [rec]
    (sent,) = telemetry.named(MODEL_EVENT)
    assert sent == {
        "purpose": rec.purpose.value,
        "model": "m",
        "input_tokens": 10,
        "output_tokens": 2,
        "ok": True,
    }


def test_values_are_plain_and_long_text_is_cut() -> None:
    telemetry = MemoryTelemetry()
    telemetry.event("Thing", text="x" * 1000, missing=None, count=3, tags=["a"], password="p")
    ((_, attrs),) = telemetry.events
    assert len(str(attrs["text"])) == 255
    assert "missing" not in attrs and attrs["count"] == 3
    assert attrs["tags"] == "['a']" and attrs["password"] == "***"


class FakeAgent:
    """Stands in for `newrelic.agent`."""

    def __init__(self, fail_register: bool = False, fail_record: bool = False) -> None:
        self.settings = types.SimpleNamespace(license_key=None, app_name=None)
        self.registered: list[float] = []
        self.recorded: list[tuple[str, dict[str, Any], Any]] = []
        self.shutdown: list[float] = []
        self.fail_register, self.fail_record = fail_register, fail_record

    def initialize(self) -> None:
        return None

    def global_settings(self) -> Any:
        return self.settings

    def register_application(self, timeout: float) -> str:
        if self.fail_register:
            raise RuntimeError("cannot connect")
        self.registered.append(timeout)
        return "app"

    def record_custom_event(self, name: str, params: dict[str, Any], application: Any) -> None:
        if self.fail_record:
            raise RuntimeError("lost")
        self.recorded.append((name, params, application))

    def shutdown_agent(self, timeout: float) -> None:
        self.shutdown.append(timeout)


def settings(**kw: Any) -> TelemetrySettings:
    return TelemetrySettings(new_relic_license_key="k", new_relic_app_name="sample", **kw)


async def test_new_relic_connects_at_the_first_event_and_sends() -> None:
    agent = FakeAgent()
    telemetry = NewRelicTelemetry(settings(telemetry_startup_s=3), agent)
    assert agent.registered == []  # building it connects nothing
    telemetry.event("Thing", count=1)
    telemetry.event("Thing", count=2)
    assert agent.registered == [3]
    assert (agent.settings.license_key, agent.settings.app_name) == ("k", "sample")
    assert [p["count"] for _, p, _ in agent.recorded] == [1, 2]
    assert agent.recorded[0][2] == "app"
    await telemetry.aclose()
    assert agent.shutdown == [10.0]


async def test_new_relic_that_cannot_start_or_send_never_raises() -> None:
    down = NewRelicTelemetry(settings(), FakeAgent(fail_register=True))
    down.event("Thing")
    down.event("Thing")
    await down.aclose()
    lossy = NewRelicTelemetry(settings(), FakeAgent(fail_record=True))
    lossy.event("Thing")


async def test_closing_before_any_event_sends_nothing() -> None:
    agent = FakeAgent()
    await NewRelicTelemetry(settings(), agent).aclose()
    assert agent.shutdown == []


def test_without_a_key_nothing_is_sent() -> None:
    assert isinstance(build_telemetry(TelemetrySettings()), NoTelemetry)


def test_with_a_key_and_the_agent_new_relic_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    package = types.ModuleType("newrelic")
    package.agent = FakeAgent()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "newrelic", package)
    monkeypatch.setitem(sys.modules, "newrelic.agent", package.agent)  # type: ignore[attr-defined]
    assert isinstance(build_telemetry(settings()), NewRelicTelemetry)


def test_with_a_key_but_no_agent_nothing_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "newrelic", None)
    monkeypatch.setitem(sys.modules, "newrelic.agent", None)
    assert isinstance(build_telemetry(settings()), NoTelemetry)


def test_with_a_key_build_deps_watches_failures_and_model_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lynxlib.deps import Settings, build_deps

    package = types.ModuleType("newrelic")
    package.agent = FakeAgent()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "newrelic", package)
    monkeypatch.setitem(sys.modules, "newrelic.agent", package.agent)  # type: ignore[attr-defined]
    deps = build_deps(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url="postgresql+asyncpg://nobody:x@127.0.0.1:1/none",
            new_relic_license_key="k",
        )
    )
    try:
        assert isinstance(deps.telemetry, NewRelicTelemetry)
        assert isinstance(deps.llm.sink, TelemetryUsageSink)  # type: ignore[attr-defined]
        assert deps.failure_handler in logging.getLogger("lynx").handlers
    finally:
        handler = deps.failure_handler
        assert handler is not None
        unwatch_failures(handler)
    assert handler not in logging.getLogger("lynx").handlers
