"""Firecrawl does what local reading cannot: OCR of scans, and pages built by JavaScript.

Each request costs credits, so a caller converts only new or changed documents."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Self

import httpx

from lynxlib.core.log import get_logger
from lynxlib.core.pacing import RateLimiter
from lynxlib.documents.document import Document
from lynxlib.documents.settings import DocumentSettings
from lynxlib.documents.text import storable

log = get_logger("documents")

FIRECRAWL_URL = "https://api.firecrawl.dev/v2/scrape"
FIRECRAWL_UPLOAD_URL = "https://api.firecrawl.dev/v2/parse"
RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
MAX_ATTEMPTS = 3
CONCURRENCY = 2  # what Firecrawl's free plan allows
CONNECT_TIMEOUT_S = 10.0  # an unreachable host must not cost the whole timeout each attempt
MAX_RETRY_AFTER_S = 60.0
TIMEOUT_S = 150.0
OCR_TIMEOUT_S = 330.0  # a long scan can take Firecrawl its own limit of 300 s


@dataclass(frozen=True)
class Reading:
    text: str
    complete: bool  # False: the document still needs converting
    # True: the service was asked and could not read this very document. It does not count in
    # comparisons: two readings are equal when they give the same text.
    unreadable: bool = field(default=False, compare=False)


def _refuses_the_document(status: int) -> bool:
    """A refusal that another document would not get: not the key, the credits, the rate limit
    or a fault of the service."""
    return 400 <= status < 500 and status not in (401, 402, 403, 429)


def _report_missing_pages(url: str, metadata: object) -> None:
    """Warn when a PDF was only partly read. Both counts are taken as optional."""
    if not isinstance(metadata, dict):
        return
    read, total = metadata.get("numPages"), metadata.get("totalPages")
    if isinstance(read, int) and isinstance(total, int) and read < total:
        log.warning(
            "convert.pages_missing",
            "Only part of the PDF was read",
            url=url,
            pages_read=read,
            pages_total=total,
        )


def _with_pages(doc: Document, data: dict[str, Any], markdown: str) -> str:
    """The document's text with the pages that were read in their places. Should the answer not
    say which text is of which page, all of it goes at the end."""
    texts = list(doc.page_texts)
    pages = data.get("pages")
    placed = False
    for page in pages if isinstance(pages, list) else ():
        number, text = (page.get("pageNumber"), page.get("markdown")) if page else (None, None)
        if isinstance(number, int) and 1 <= number <= len(doc.unread) and isinstance(text, str):
            placed = True
            if text := storable(text).strip():
                texts[doc.unread[number - 1]] = text
    if not placed and markdown:
        texts.append(markdown)
    return "\n".join(texts)


class Converter:
    """Make one per run: once the credits run out, it asks for nothing more.

    Without a key, after a failure or out of credits, `read` gives the local text, marked
    incomplete.
    """

    def __init__(
        self,
        settings: DocumentSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._key = settings.firecrawl_api_key
        self._max_pages = settings.firecrawl_max_pages
        self._client = httpx.AsyncClient(transport=transport)
        self._slots = asyncio.Semaphore(CONCURRENCY)
        self._sleep = sleep
        self._pacer = RateLimiter(
            settings.firecrawl_requests_per_minute, burst=1, monotonic=monotonic, sleep=self._pause
        )
        self._out_of_credits = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def read(self, doc: Document) -> Reading:
        """The local text, or Markdown from Firecrawl for a document that needs converting.

        When `complete` is False, use the text but try the document again on a later run:
        do not record it as done, or an unchanged fingerprint will keep it unconverted.
        """
        if doc.convert is None:
            return Reading(doc.text, complete=True)
        if not self._key.get_secret_value() or self._out_of_credits:
            return Reading(doc.text, complete=False)
        try:
            markdown, unreadable = await self._scrape(doc)
        except Exception as exc:
            # Only the type: an error's message can quote the header that holds the key.
            log.warning(
                "convert.failed", "Conversion failed", url=doc.url, reason=type(exc).__name__
            )
            return Reading(doc.text, complete=False)
        if markdown is None:
            return Reading(doc.text, complete=False, unreadable=unreadable)
        # An empty answer is complete: asking again would spend credits for the same nothing.
        return Reading(markdown or doc.text, complete=True)

    async def _pause(self, seconds: float) -> None:
        """The pacer's wait, pointless once nothing more will be sent."""
        if not self._out_of_credits:
            await self._sleep(seconds)

    def _body(self, doc: Document) -> dict[str, Any]:
        body: dict[str, Any] = {
            "url": doc.url,
            "formats": ["markdown"],
            "onlyMainContent": True,
            "maxAge": 0,  # only changed documents are sent, so a cached copy would be stale
            "timeout": 120_000,
        }
        if doc.convert in ("ocr", "ocr_pages"):
            parser: dict[str, Any] = {"type": "pdf", "mode": "ocr"}
            if doc.convert == "ocr_pages":
                parser["pages"] = True  # the text of each page apart
            if self._max_pages:
                parser["maxPages"] = self._max_pages
            body["parsers"] = [parser]
            body["timeout"] = 300_000
        if doc.selector:
            body["includeTags"] = [doc.selector]
        return body

    def _request(self, doc: Document) -> dict[str, Any]:
        """Where to send a document and what: its address, or a file of the pages to read."""
        body = self._body(doc)
        if doc.convert != "ocr_pages":
            return {"url": FIRECRAWL_URL, "json": body}
        options = {k: v for k, v in body.items() if k not in ("url", "maxAge")}
        return {
            "url": FIRECRAWL_UPLOAD_URL,
            "files": {
                "file": ("pages.pdf", doc.excerpt, "application/pdf"),
                "options": (None, json.dumps(options), "application/json"),
            },
        }

    async def _scrape(self, doc: Document) -> tuple[str | None, bool]:
        """The main content as Markdown, perhaps empty, or None if Firecrawl did not give it, and
        then whether it could not read this document."""
        request = self._request(doc)
        key = self._key.get_secret_value()
        headers = {"Authorization": f"Bearer {key}"}
        timeout = httpx.Timeout(
            TIMEOUT_S if doc.convert == "render" else OCR_TIMEOUT_S, connect=CONNECT_TIMEOUT_S
        )
        status: int | str
        for attempt in range(1, MAX_ATTEMPTS + 1):
            async with self._slots:
                # Paced here, not before the slot, or a turn is spent while still queueing.
                await self._pacer.acquire()
                if self._out_of_credits:  # found out while this one waited
                    return None, False
                try:
                    response = await self._client.post(**request, headers=headers, timeout=timeout)
                except httpx.HTTPError as exc:
                    status, wait = type(exc).__name__, 2.0**attempt
                else:
                    status = response.status_code
                    if status == 200:
                        data = response.json().get("data") or {}
                        markdown = storable(data.get("markdown") or "").strip()
                        log.info("convert.done", "Converted", url=doc.url, chars=len(markdown))
                        _report_missing_pages(doc.url, data.get("metadata"))
                        if doc.convert == "ocr_pages":
                            markdown = _with_pages(doc, data, markdown)
                        return markdown, False
                    if status == 402:
                        if not self._out_of_credits:
                            self._out_of_credits = True
                            log.warning(
                                "convert.out_of_credits",
                                "Firecrawl credits exhausted; using local text from here on",
                                url=doc.url,
                                status=status,
                            )
                        return None, False
                    if status not in RETRY_STATUSES:
                        reason = response.text.replace(key, "***")[:200]
                        log.warning(
                            "convert.failed",
                            "Conversion failed",
                            url=doc.url,
                            status=status,
                            reason=reason,
                        )
                        return None, _refuses_the_document(status)
                    retry_after = response.headers.get("retry-after", "")
                    wait = (
                        min(float(retry_after), MAX_RETRY_AFTER_S)
                        if retry_after.isdecimal()
                        else 2.0**attempt * 5
                    )
            # A scan that outlasted the longest wait would again, and may be charged each time.
            if doc.convert != "render" and status in (408, "ReadTimeout"):
                log.warning(
                    "convert.failed",
                    "Conversion failed",
                    url=doc.url,
                    status=status,
                    reason="the scan took too long",
                )
                return None, True
            if attempt < MAX_ATTEMPTS:
                log.info(
                    "convert.retry",
                    "Retrying",
                    url=doc.url,
                    status=status,
                    attempt=attempt,
                    wait_s=wait,
                )
                await self._sleep(wait)
        log.warning(
            "convert.failed",
            "Conversion failed",
            url=doc.url,
            status=status,
            reason=f"gave up after {MAX_ATTEMPTS} attempts",
        )
        return None, False
