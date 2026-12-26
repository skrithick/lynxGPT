"""Telemetry: what a run, a source and a size report, and that nothing private is ever sent."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from logfire.testing import TestExporter
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from lynxlib.core.errors import Conflict, LynxError
from lynxlib.core.log import bind, configure_logging, get_logger
from lynxlib.deps import Settings, build_deps
from lynxlib.telemetry import (
    Telemetry,
    TelemetrySettings,
    measure,
    report_source,
    start_telemetry,
    track_run,
    tracked,
)
from lynxlib.telemetry.send import error_kind
from lynxlib.web.app import create_app

log = get_logger("test")


@dataclass
class Sent:
    telemetry: Telemetry
    exporter: TestExporter

    @property
    def spans(self) -> list[dict[str, Any]]:
        return self.exporter.exported_spans_as_dict(parse_json_attributes=True)

    @property
    def lines(self) -> list[dict[str, Any]]:
        return [span["attributes"] for span in self.spans]

    def of(self, event: str) -> list[dict[str, Any]]:
        return [line for line in self.lines if line["event"] == event]


@pytest.fixture
def sent() -> Iterator[Sent]:
    configure_logging("INFO")
    exporter = TestExporter()
    telemetry = start_telemetry(
        TelemetrySettings(logfire_token="test"),
        send_to_logfire=False,
        additional_span_processors=[SimpleSpanProcessor(exporter)],
    )
    assert telemetry is not None
    yield Sent(telemetry, exporter)
    asyncio.run(telemetry.aclose())


def test_nothing_starts_without_a_token() -> None:
    before = list(logging.getLogger().handlers)
    assert start_telemetry(TelemetrySettings(logfire_token="")) is None
    assert logging.getLogger().handlers == before


def test_a_service_that_cannot_start_stops_nothing() -> None:
    assert start_telemetry(TelemetrySettings(logfire_token="test"), no_such_option=1) is None


def test_private_fields_are_never_sent(sent: Sent) -> None:
    secret = "asha@example.com asked about her marks"
    with bind(ip="10.1.2.3", session_id="s-81"):
        log.warning(
            "thing.failed",
            f"A thing failed: {secret}",
            question=secret,
            q=secret,
            email=secret,
            user_id=81,
            error=f"ValueError({secret!r})",
            reason=secret,
            path="/api/things?q=asha",
            url="https://asha:pw@example.org/page?token=asha#asha",
            count=3,
            model="small",
        )
    logging.getLogger("somebody.else").warning("%s", secret)
    logging.getLogger("somebody.else").info("%s", secret)
    everything = json.dumps(sent.spans).lower()
    for private in ("asha", "marks", "10.1.2.3", "s-81", "81,", "pw@"):
        assert private not in everything
    (ours, theirs) = sent.lines
    assert ours["app"] == "test"
    raw = sent.exporter.exported_spans[0].attributes  # `spans` shortens the path
    assert raw is not None and raw["code.filepath"] == ""
    assert ours["logfire.msg"] == "A thing failed"
    assert ours["count"] == 3 and ours["model"] == "small"
    assert ours["error"] == "ValueError" and ours["error_kind"] == "other"
    assert ours["url"] == "https://example.org/page" and ours["path"] == "/api/things"
    assert theirs["component"] == "somebody.else"


def test_the_name_of_the_computer_is_not_sent(sent: Sent) -> None:
    log.info("thing.done", "Done")
    resource = sent.exporter.exported_spans[0].resource.attributes
    assert resource["host.name"] == resource["host.id"] == "hidden"
    assert socket.gethostname() not in str(dict(resource))


def test_a_line_that_cannot_be_sent_is_let_go(sent: Sent, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError

    monkeypatch.setattr(sent.telemetry._logfire, "log", broken)
    log.info("thing.done", "Done")


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("LLMQuotaError", "quota"),
        ("llm_quota", "quota"),
        ("LLMAuthError", "key"),
        ("ConnectTimeout", "timeout"),
        ("rate_limit", "rate_limited"),
        ("OperationalError", "database"),
        ("gaierror", "network"),
        ("KeyError", "other"),
        ("", "other"),
    ],
)
def test_errors_have_a_kind(name: str, kind: str) -> None:
    assert error_kind(name) == kind


@dataclass
class Summary:
    added: int = 2
    lost: list[str] = field(default_factory=lambda: ["a", "b"])
    boards: dict[str, int] = field(default_factory=lambda: {"ok": 5})
    stopped_by: str | None = "quota"
    title: str = "not a number"


def test_a_run_reports_its_numbers_and_what_was_logged_inside(sent: Sent) -> None:
    @tracked("shop.import")
    async def work(value: int) -> Summary:
        """Kept."""
        log.info("thing.done", "Done")
        return Summary(added=value)

    assert asyncio.run(work(7)).added == 7
    assert work.__doc__ == "Kept."
    inside, done = sent.lines
    assert inside["run"] == done["run"] == "shop.import" and done["app"] == "shop"
    assert inside["run_id"] == done["run_id"]
    assert (done["added"], done["lost"], done["boards_ok"]) == (7, 2, 5)
    assert done["stopped_by"] == "quota" and "title" not in done
    assert done["event"] == "run.done" and done["seconds"] >= 0


def test_a_run_that_fails_is_reported_and_still_fails(sent: Sent) -> None:
    @tracked("shop.import")
    async def work(exc: BaseException) -> None:
        raise exc

    for exc in (ValueError("secret"), Conflict("secret"), asyncio.CancelledError()):
        with pytest.raises(type(exc)):
            asyncio.run(work(exc))
    failed, refused, stopped = sent.spans
    assert failed["attributes"]["event"] == refused["attributes"]["event"] == "run.failed"
    assert failed["attributes"]["error"] == "ValueError"
    assert stopped["attributes"]["event"] == "run.stopped"
    assert failed["attributes"]["logfire.level_num"] > refused["attributes"]["logfire.level_num"]
    assert "secret" not in json.dumps(sent.spans)


def test_a_quiet_run_is_reported_only_if_it_did_something(sent: Sent) -> None:
    for added in (0, 1):
        with track_run("shop.import", quiet=True) as run:
            run["added"] = added
    assert [line["added"] for line in sent.of("run.done")] == [1]


def test_a_source_that_lost_most_of_its_records_is_marked(sent: Sent) -> None:
    for ok, found, before in ((True, 5, 300), (True, 290, 300), (True, 1, 4), (False, 0, 300)):
        report_source("acme", ok=ok, status="x", found=found, before=before)
    report_source("new", ok=True, status="x", found=1)
    report_source(
        "acme",
        ok=False,
        status="failed",
        problem="api: ParseError: 'asha' broke; html: see https://a.org/x?key=asha",
    )
    lines = sent.of("source.read")
    assert [line["dropped"] for line in lines] == [True, False, False, False, False, False]
    assert lines[-1]["problem"] == "api: ParseError; html: see https://a.org/x"


def test_sizes_are_read_again_and_again_and_one_may_fail(sent: Sent) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            raise asyncio.CancelledError

    async def good() -> dict[str, float | None]:
        return {"items": 4, "age": None}

    async def bad() -> dict[str, float | None]:
        raise OSError("secret")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(measure({"shop.bad": bad, "shop.good": good}, 60, sleep=sleep))
    assert waits == [60, 60]
    assert [line["items"] for line in sent.of("gauge.read")] == [4, 4]
    assert sent.of("gauge.failed")[0]["error"] == "OSError"
    asyncio.run(measure({"shop.good": good}, 0))  # off


def test_requests_are_logged_by_route_not_by_address(sent: Sent) -> None:
    shop = APIRouter()

    @shop.get("/items/{name}")
    async def item(name: str) -> dict[str, str]:
        log.info("thing.done", "Done")
        if name == "bad":
            raise LynxError("no")
        return {"name": name}

    @shop.get("/stream")
    async def stream() -> StreamingResponse:
        async def parts() -> AsyncIterator[bytes]:
            yield b"a"
            await asyncio.sleep(0.3)
            yield b"b"

        return StreamingResponse(parts())

    async def visit() -> None:
        settings = Settings(_env_file=None, telemetry_every_s=0)  # type: ignore[call-arg]
        deps = build_deps(settings, database_optional=True)
        deps.telemetry = sent.telemetry
        configured = logging.getLogger().handlers
        if sent.telemetry._handler not in configured:
            logging.getLogger().addHandler(sent.telemetry._handler)
        app = create_app(deps, mounts=[("shop", shop)])
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for path in ("items/asha?q=asha", "items/bad", "stream", "asha"):
                await client.get(f"/api/shop/{path}")
            await client.get("/api/asha")
            await client.get("/")

    asyncio.run(visit())
    found = sent.of("web.request")
    assert [(r["route"], r["status"]) for r in found] == [
        ("/api/shop/items/{name}", 200),
        ("/api/shop/items/{name}", 500),
        ("/api/shop/stream", 200),
        ("unknown", 404),
        ("unknown", 404),
    ]
    assert [r["app"] for r in found] == ["shop"] * 4 + ["server"]
    assert found[2]["seconds"] - found[2]["first_byte_s"] > 0.15  # the first piece, then the rest
    assert sent.of("thing.done")[0]["request_id"] == found[0]["request_id"]
    assert "asha" not in json.dumps(sent.spans)


@pytest.mark.filterwarnings("ignore")  # it says that the service cannot be reached
def test_a_service_that_is_away_holds_up_nothing() -> None:
    """Sending is in the background, and closing waits only so long."""
    from logfire import AdvancedOptions

    configure_logging("INFO")
    telemetry = start_telemetry(
        TelemetrySettings(logfire_token="test"),
        advanced=AdvancedOptions(base_url="http://127.0.0.1:1"),
    )
    assert telemetry is not None
    started = time.monotonic()
    for _ in range(200):
        log.info("thing.done", "Done")
    assert time.monotonic() - started < 2
    asyncio.run(telemetry.aclose())
    assert time.monotonic() - started < 15
