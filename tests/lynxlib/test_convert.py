"""Converting scans and near-empty pages: the request, the retries, the pacing and the fallbacks."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine
from dataclasses import replace
from functools import partial
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from lynxlib.core.log import JsonFormatter
from lynxlib.documents import Converter, Document, DocumentSettings, Reading

Reply = Callable[[httpx.Request], httpx.Response]
AsyncReply = Callable[[httpx.Request], Coroutine[Any, Any, httpx.Response]]

SCAN = Document("https://example.org/scan.pdf", "scan", "local bits", "digest", convert="ocr")


class Clock:
    """Time that moves only when something sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


def converter(reply: Reply | AsyncReply, clock: Clock | None = None, **over: Any) -> Converter:
    clock = clock or Clock()
    values: dict[str, Any] = {"firecrawl_api_key": "fc-test", "firecrawl_requests_per_minute": 0}
    return Converter(
        DocumentSettings(_env_file=None, **values | over),
        transport=httpx.MockTransport(reply),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def markdown(text: str, **metadata: object) -> httpx.Response:
    data = {"markdown": text, "metadata": metadata}
    return httpx.Response(200, json={"success": True, "data": data})


def replies(*responses: httpx.Response) -> tuple[list[httpx.Request], Reply]:
    """Answers with each response in turn, and the last one from then on."""
    sent: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return responses[min(len(sent), len(responses)) - 1]

    return sent, reply


def no_request(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request to {request.url}")


def logged(caplog: pytest.LogCaptureFixture) -> str:
    """Every line as it would be written, fields included."""
    return "\n".join(JsonFormatter().format(r) for r in caplog.records)


def warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.WARNING]


# --- the request ------------------------------------------------------------------------------


async def test_sends_a_main_content_markdown_request() -> None:
    sent, reply = replies(markdown("# Fees\n\nDetails"))
    page = Document("https://example.org/fees", "Fees", "Loading", "Loading", convert="render")
    async with converter(reply) as c:
        assert await c.read(page) == Reading("# Fees\n\nDetails", True)
    (request,) = sent
    assert request.method == "POST"
    assert str(request.url) == "https://api.firecrawl.dev/v2/scrape"
    assert request.headers["Authorization"] == "Bearer fc-test"
    assert json.loads(request.content) == {
        "url": "https://example.org/fees",
        "formats": ["markdown"],
        "onlyMainContent": True,
        "maxAge": 0,
        "timeout": 120_000,
    }


async def test_the_main_content_selector_is_sent_as_include_tags() -> None:
    sent, reply = replies(markdown("ok"))
    page = Document(
        "https://example.org/fees", "Fees", "", "", convert="render", selector="div.inner-content"
    )
    async with converter(reply) as c:
        await c.read(page)
    assert json.loads(sent[0].content)["includeTags"] == ["div.inner-content"]


async def test_a_scan_asks_for_every_page_by_default() -> None:
    sent, reply = replies(markdown("ok"))
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("ok", True)
    body = json.loads(sent[0].content)
    assert body["parsers"] == [{"type": "pdf", "mode": "ocr"}]
    assert "includeTags" not in body


async def test_a_page_cap_set_on_purpose_is_sent() -> None:
    sent, reply = replies(markdown("ok"))
    async with converter(reply, firecrawl_max_pages=7) as c:
        await c.read(SCAN)
    assert json.loads(sent[0].content)["parsers"] == [{"type": "pdf", "mode": "ocr", "maxPages": 7}]


MIXED = Document(
    "https://example.org/mixed.pdf", "mixed", "one\n\n\nfour", "digest", convert="ocr_pages",
    page_texts=("one", "", "", "four"), unread=(1, 2), excerpt=b"%PDF-excerpt",
)  # fmt: skip


def pages_read(text: str, *pages: object) -> httpx.Response:
    return httpx.Response(200, json={"data": {"markdown": text, "pages": list(pages)}})


async def test_only_the_unread_pages_are_sent_and_put_in_their_places() -> None:
    two = {"pageNumber": 1, "markdown": "two"}
    sent, reply = replies(pages_read("two three", {"pageNumber": 2, "markdown": "three"}, two))
    async with converter(reply, firecrawl_max_pages=7) as c:
        assert await c.read(MIXED) == Reading("one\ntwo\nthree\nfour", True)
    (request,) = sent
    assert str(request.url) == "https://api.firecrawl.dev/v2/parse"
    assert request.headers["Authorization"] == "Bearer fc-test"
    assert request.headers["Content-Type"].startswith("multipart/form-data")
    assert b"%PDF-excerpt" in request.content
    assert MIXED.url.encode() not in request.content
    options = json.loads(request.content.split(b"application/json\r\n\r\n")[1].split(b"\r\n")[0])
    assert options == {
        "formats": ["markdown"],
        "onlyMainContent": True,
        "timeout": 300_000,
        "parsers": [{"type": "pdf", "mode": "ocr", "pages": True, "maxPages": 7}],
    }
    assert request.extensions["timeout"]["read"] == 330


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (markdown("two three"), "one\n\n\nfour\ntwo three"),  # which page is which is not said
        (pages_read("x", None, {"pageNumber": 9, "markdown": "x"}), "one\n\n\nfour\nx"),
        (pages_read("", {"pageNumber": 1, "markdown": " "}), "one\n\n\nfour"),
        (markdown(""), "one\n\n\nfour"),
    ],
)
async def test_an_odd_answer_loses_no_text(answer: httpx.Response, text: str) -> None:
    _, reply = replies(answer)
    async with converter(reply) as c:
        assert await c.read(MIXED) == Reading(text, True)


async def test_unread_pages_that_fail_leave_the_text_there_is() -> None:
    _, reply = replies(httpx.Response(402))
    async with converter(reply) as c:
        assert await c.read(MIXED) == Reading(MIXED.text, False)


@pytest.mark.parametrize("pages", [-1, 10_001])
def test_a_page_cap_firecrawl_cannot_take_is_refused(pages: int) -> None:
    with pytest.raises(ValidationError):
        DocumentSettings(_env_file=None, firecrawl_max_pages=pages)


@pytest.mark.parametrize(
    ("kind", "wait_ms", "read_s"), [("ocr", 300_000, 330), ("render", 120_000, 150)]
)
async def test_a_scan_is_given_longer(kind: Any, wait_ms: int, read_s: int) -> None:
    sent, reply = replies(markdown("ok"))
    async with converter(reply) as c:
        await c.read(replace(SCAN, convert=kind))
    assert json.loads(sent[0].content)["timeout"] == wait_ms
    assert sent[0].extensions["timeout"]["read"] == read_s
    assert sent[0].extensions["timeout"]["connect"] == 10


async def test_missing_pages_are_reported(caplog: pytest.LogCaptureFixture) -> None:
    _, reply = replies(markdown("part", numPages=10, totalPages=42))
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("part", True)
    (record,) = warnings(caplog)
    fields = record.__dict__["lynx"][2]
    assert fields == {"url": SCAN.url, "pages_read": 10, "pages_total": 42}


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"numPages": 3},
        {"totalPages": 3},
        {"numPages": 3, "totalPages": 3},
        {"numPages": "1", "totalPages": "3"},
    ],
)
async def test_no_page_warning_without_a_known_gap(
    metadata: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    _, reply = replies(markdown("ok", **metadata))
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("ok", True)
    assert warnings(caplog) == []


async def test_the_reply_is_made_storable() -> None:
    # Sent as raw JSON: a lone surrogate can arrive escaped, but not as bytes.
    raw = rb'{"data": {"markdown": "  a\u0000b\ud800  "}}'
    _, reply = replies(httpx.Response(200, content=raw))
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("ab\ufffd", True)


# --- when nothing is asked ---------------------------------------------------------------------


async def test_local_text_needs_no_request() -> None:
    doc = Document("https://example.org/a", "A", "all here", "all here")
    async with converter(no_request) as c:
        assert await c.read(doc) == Reading("all here", True)


async def test_no_key_falls_back_to_local_text() -> None:
    async with converter(no_request, firecrawl_api_key="") as c:
        assert await c.read(SCAN) == Reading("local bits", False)


async def test_no_credits_left_leaves_later_documents_incomplete() -> None:
    sent, reply = replies(httpx.Response(402))
    async with converter(reply) as c:
        await c.read(SCAN)
        page = replace(SCAN, convert="render")
        assert await c.read(page) == Reading("local bits", False)
        done = Document("https://example.org/a", "A", "all here", "all here")
        assert await c.read(done) == Reading("all here", True)
    assert len(sent) == 1


# --- scans that take too long --------------------------------------------------------------------


def failing(error: type[httpx.TransportError]) -> tuple[list[httpx.Request], Reply]:
    sent: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise error("failed", request=request)

    return sent, reply


@pytest.mark.parametrize(
    ("answering", "status"),
    [
        (partial(replies, httpx.Response(408)), 408),
        (partial(failing, httpx.ReadTimeout), "ReadTimeout"),
    ],
    ids=["408", "read-timeout"],
)
async def test_a_scan_that_takes_too_long_is_not_sent_again(
    answering: Callable[[], tuple[list[httpx.Request], Reply]],
    status: int | str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sent, reply = answering()
    clock = Clock()
    async with converter(reply, clock) as c:
        assert await c.read(SCAN) == Reading("local bits", False)
    assert len(sent) == 1
    assert clock.slept == []
    (record,) = warnings(caplog)
    fields = record.__dict__["lynx"][2]
    assert fields == {"url": SCAN.url, "status": status, "reason": "the scan took too long"}


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_a_scan_that_could_not_connect_is_retried(
    error: type[httpx.TransportError],
) -> None:
    sent, reply = failing(error)
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("local bits", False)
    assert len(sent) == 3


async def test_a_page_that_timed_out_is_retried() -> None:
    page = replace(SCAN, convert="render")
    for sent, reply in (replies(httpx.Response(408)), failing(httpx.ReadTimeout)):
        async with converter(reply) as c:
            assert await c.read(page) == Reading("local bits", False)
        assert len(sent) == 3


# --- documents the service cannot read -----------------------------------------------------------


@pytest.mark.parametrize("status", [400, 404, 413, 415, 422])
async def test_a_refused_document_is_reported_unreadable(status: int) -> None:
    _, reply = replies(httpx.Response(status))
    async with converter(reply) as c:
        reading = await c.read(SCAN)
    assert (reading.text, reading.complete, reading.unreadable) == ("local bits", False, True)


@pytest.mark.parametrize(
    "answering",
    [partial(replies, httpx.Response(408)), partial(failing, httpx.ReadTimeout)],
    ids=["408", "read-timeout"],
)
async def test_a_scan_that_takes_too_long_is_unreadable(
    answering: Callable[[], tuple[list[httpx.Request], Reply]],
) -> None:
    _, reply = answering()
    async with converter(reply) as c:
        assert (await c.read(SCAN)).unreadable


@pytest.mark.parametrize(
    "answering",
    [
        *(partial(replies, httpx.Response(s)) for s in (401, 402, 403, 429, 500, 501, 503, 520)),
        partial(failing, httpx.ConnectError),
        partial(failing, httpx.ConnectTimeout),
    ],
)
async def test_a_failing_service_says_nothing_about_the_document(
    answering: Callable[[], tuple[list[httpx.Request], Reply]],
) -> None:
    _, reply = answering()
    async with converter(reply) as c:
        reading = await c.read(SCAN)
    assert (reading.complete, reading.unreadable) == (False, False)


async def test_a_page_that_timed_out_is_not_unreadable() -> None:
    _, reply = failing(httpx.ReadTimeout)
    async with converter(reply) as c:
        assert not (await c.read(replace(SCAN, convert="render"))).unreadable


# --- retries and pacing -------------------------------------------------------------------------


async def test_retries_a_rate_limit_then_succeeds() -> None:
    clock = Clock()
    sent, reply = replies(httpx.Response(429, headers={"retry-after": "1"}), markdown("ok"))
    async with converter(reply, clock) as c:
        assert await c.read(SCAN) == Reading("ok", True)
    assert len(sent) == 2
    assert clock.slept == [1.0]


@pytest.mark.parametrize(("asked", "waited"), [("60", 60), ("61", 60), ("86400", 60)])
async def test_a_long_retry_after_is_capped(asked: str, waited: int) -> None:
    clock = Clock()
    _, reply = replies(httpx.Response(429, headers={"retry-after": asked}), markdown("ok"))
    async with converter(reply, clock) as c:
        assert await c.read(SCAN) == Reading("ok", True)
    assert clock.slept == [waited]


async def test_a_retry_after_that_is_not_a_number_is_ignored() -> None:
    clock = Clock()
    asked = "\u00b2".encode("latin-1")  # a digit to str.isdigit, not to float
    _, reply = replies(httpx.Response(429, headers=[(b"retry-after", asked)]), markdown("ok"))
    async with converter(reply, clock) as c:
        assert await c.read(SCAN) == Reading("ok", True)
    assert clock.slept == [10.0]


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
async def test_gives_up_after_three_attempts(status: int) -> None:
    clock = Clock()
    sent, reply = replies(httpx.Response(status))
    async with converter(reply, clock) as c:
        assert await c.read(replace(SCAN, convert="render")) == Reading("local bits", False)
    assert len(sent) == 3
    assert clock.slept == [10, 20]


async def test_a_transport_error_is_retried_sooner() -> None:
    clock = Clock()
    calls = []

    def reply(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ConnectError("no route", request=request)

    async with converter(reply, clock) as c:
        assert await c.read(SCAN) == Reading("local bits", False)
    assert len(calls) == 3
    assert clock.slept == [2, 4]


async def test_pacing_spaces_request_starts() -> None:
    clock = Clock()
    _, reply = replies(markdown("ok"))
    async with converter(reply, clock, firecrawl_requests_per_minute=10) as c:
        await c.read(SCAN)
        assert clock.slept == []
        await c.read(SCAN)
    assert clock.slept == [6.0]


async def test_retries_are_paced_too() -> None:
    clock = Clock()
    _, reply = replies(httpx.Response(429, headers={"retry-after": "1"}), markdown("ok"))
    async with converter(reply, clock, firecrawl_requests_per_minute=10) as c:
        assert await c.read(SCAN) == Reading("ok", True)
    assert clock.slept == [1.0, 5.0]


async def test_requests_queued_behind_slow_ones_are_still_spaced() -> None:
    clock = Clock()
    sent_at: list[float] = []
    both_held, release = asyncio.Event(), asyncio.Event()

    async def reply(request: httpx.Request) -> httpx.Response:
        sent_at.append(clock.now)
        if len(sent_at) == 2:
            both_held.set()
        await release.wait()
        return markdown("ok")

    async with converter(reply, clock, firecrawl_requests_per_minute=10) as c:
        reads = [asyncio.create_task(c.read(SCAN)) for _ in range(4)]
        await asyncio.wait_for(both_held.wait(), 5)
        clock.now = 1000.0  # the slow ones took far longer than the pacing interval
        release.set()
        assert await asyncio.gather(*reads) == [Reading("ok", True)] * 4
    assert sent_at == [0.0, 6.0, 1000.0, 1006.0]


async def test_at_most_two_requests_at_once() -> None:
    running = most = 0

    async def reply(request: httpx.Request) -> httpx.Response:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        return markdown("ok")

    async with converter(reply) as c:
        assert await asyncio.gather(*(c.read(SCAN) for _ in range(5))) == [Reading("ok", True)] * 5
    assert most == 2


async def test_a_retry_wait_holds_no_slot() -> None:
    release, both_waiting = asyncio.Event(), asyncio.Event()
    calls = waits = 0

    def reply(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429) if calls <= 2 else markdown("ok")

    async def sleep(seconds: float) -> None:
        nonlocal waits
        waits += 1
        if waits == 2:
            both_waiting.set()
        await release.wait()

    settings = DocumentSettings(
        _env_file=None, firecrawl_api_key="fc-test", firecrawl_requests_per_minute=0
    )
    async with Converter(settings, transport=httpx.MockTransport(reply), sleep=sleep) as c:
        waiting = [asyncio.create_task(c.read(SCAN)) for _ in range(2)]
        await asyncio.wait_for(both_waiting.wait(), 5)
        assert await asyncio.wait_for(c.read(SCAN), 5) == Reading("ok", True)
        assert not any(task.done() for task in waiting)
        release.set()
        assert await asyncio.gather(*waiting) == [Reading("ok", True)] * 2


# --- failures -----------------------------------------------------------------------------------


async def test_out_of_credits_stops_further_requests(caplog: pytest.LogCaptureFixture) -> None:
    sent, reply = replies(httpx.Response(402))
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("local bits", False)
        assert await c.read(SCAN) == Reading("local bits", False)
    assert len(sent) == 1
    assert len(warnings(caplog)) == 1


async def test_tasks_waiting_for_a_slot_stop_when_credits_run_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = 0

    async def reply(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return httpx.Response(402)

    async with converter(reply) as c:
        assert (
            await asyncio.gather(*(c.read(SCAN) for _ in range(5)))
            == [Reading("local bits", False)] * 5
        )
    assert calls == 2  # the two already on the wire
    assert len(warnings(caplog)) == 1


async def test_no_pacing_waits_once_credits_have_run_out() -> None:
    clock = Clock()
    sent, reply = replies(httpx.Response(402))
    async with converter(reply, clock, firecrawl_requests_per_minute=10) as c:
        await asyncio.gather(*(c.read(SCAN) for _ in range(5)))
    assert len(sent) == 1
    assert len(clock.slept) <= 1


async def test_the_key_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    sent, reply = replies(httpx.Response(500, text="bad key fc-test"))
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("local bits", False)
    assert len(sent) == 3
    assert SCAN.url in logged(caplog)
    assert "fc-test" not in logged(caplog)


async def test_a_refusal_is_not_retried_and_its_body_is_cut(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sent, reply = replies(httpx.Response(401, text="bad key fc-test " + "x" * 500))
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("local bits", False)
    assert len(sent) == 1
    (record,) = warnings(caplog)
    fields = record.__dict__["lynx"][2]
    assert fields["url"] == SCAN.url
    assert fields["status"] == 401
    assert len(fields["reason"]) == 200
    assert "fc-test" not in logged(caplog)


async def test_an_error_that_quotes_the_header_is_logged_by_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    def reply(request: httpx.Request) -> httpx.Response:
        raise httpx.LocalProtocolError(f"Illegal header value {request.headers['Authorization']}")

    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("local bits", False)
    assert "LocalProtocolError" in logged(caplog)
    assert "fc-test" not in logged(caplog)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, html="<html>Down for maintenance</html>"),
        httpx.Response(200, json=["not", "an", "object"]),
    ],
    ids=["not-json", "not-an-object"],
)
async def test_a_reply_that_is_not_json_falls_back(
    response: httpx.Response, caplog: pytest.LogCaptureFixture
) -> None:
    _, reply = replies(response)
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("local bits", False)
    assert len(warnings(caplog)) == 1


async def test_empty_markdown_keeps_the_local_text_and_is_complete() -> None:
    _, reply = replies(markdown("  \n "))
    async with converter(reply) as c:
        assert await c.read(SCAN) == Reading("local bits", True)


async def test_cancellation_is_not_swallowed_and_frees_the_slot() -> None:
    in_flight: asyncio.Queue[None] = asyncio.Queue()
    release = asyncio.Event()

    async def reply(request: httpx.Request) -> httpx.Response:
        in_flight.put_nowait(None)
        await release.wait()
        return markdown("ok")

    async with converter(reply) as c:
        task = asyncio.create_task(c.read(SCAN))
        await asyncio.wait_for(in_flight.get(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        later = [asyncio.create_task(c.read(SCAN)) for _ in range(2)]
        for _ in later:  # both slots are free: the two are on the wire together
            await asyncio.wait_for(in_flight.get(), 5)
        release.set()
        assert await asyncio.gather(*later) == [Reading("ok", True)] * 2
