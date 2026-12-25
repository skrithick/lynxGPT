"""The Scrapy side of a crawl; only the child process imports it.

The rules decide what is fetched and how it is labelled; this joins them to Scrapy.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any, Self

import scrapy
from scrapy import signals
from scrapy.crawler import AsyncCrawlerProcess, Crawler
from scrapy.exceptions import CloseSpider, IgnoreRequest, StopDownload
from scrapy.http import Response, TextResponse
from scrapy.linkextractors import LinkExtractor

from lynxlib.core.log import configure_logging, get_logger
from lynxlib.crawl.rules import (
    NOT_ALLOWED_PDF,
    CrawlRules,
    Relevance,
    classify,
    drop_reason,
    fill_prompt,
    is_pdf,
    normalize,
    parse_label,
)
from lynxlib.crawl.run import CrawlError, CrawlOrder
from lynxlib.crawl.sitemap import SitemapEntry, read_sitemap, write_sitemap
from lynxlib.llm import LLMClient, Message, Purpose

log = get_logger("crawl")

_LLM_TIMEOUT_S = 30
_LABEL_TOKENS = 512  # for a one-word reply: thinking may count towards the limit
_MAX_BYTES = 32 * 1024 * 1024  # a page larger than this is not read into memory


@dataclass
class Seen:
    """What happened, to say why a crawl got nothing. Dicts keep first-seen order."""

    fetched: int = 0
    errors: dict[str, None] = field(default_factory=dict)  # "HTTP 500"
    failures: dict[str, None] = field(default_factory=dict)  # "ConnectionRefusedError"
    dropped: dict[str, None] = field(default_factory=dict)  # the rules' reasons


class SiteSpider(scrapy.Spider):
    """Breadth first from the start URLs. Pages labelled "skip" are neither stored nor followed."""

    name = "site"

    def __init__(self, order: CrawlOrder, llm: LLMClient | None) -> None:
        super().__init__()
        self.order = order
        self.llm = llm
        self.seen = Seen()
        self.entries = read_sitemap(order.sitemap)
        self.known = {e["url"] for e in self.entries}
        self.new = 0
        # The rules decide, not the extractor. Where they read link texts, a page's every link to
        # a URL counts, not just the first.
        self.by_text = bool(order.rules.pdf_allow_link_text)
        self.links = LinkExtractor(deny_extensions=[], unique=not self.by_text)

    async def start(self) -> AsyncIterator[scrapy.Request]:
        for start in self.order.rules.start_urls:
            url = normalize(self.order.rules, start)
            if reason := drop_reason(self.order.rules, url):  # also: Request refuses some
                self.seen.dropped[reason] = None
                continue
            yield scrapy.Request(url, dont_filter=True)

    def parse(self, response: Response) -> Iterator[scrapy.Request]:
        relevance: Relevance = response.meta["relevance"]
        if relevance == "skip":
            return
        pdf = is_pdf(response.url, _content_type(response))
        self._add(response, relevance, pdf)
        if pdf or not isinstance(response, TextResponse):
            return
        for link in self.links.extract_links(response):
            url, text = normalize(self.order.rules, link.url), link.text.strip()
            # Not even requested: a URL is requested once, and a later link may have a better text.
            if self.by_text and drop_reason(self.order.rules, url, text) == NOT_ALLOWED_PDF:
                self.seen.dropped[NOT_ALLOWED_PDF] = None
                continue
            yield response.follow(url, meta={"discovered_from": response.url, "link_text": text})

    def _add(self, response: Response, relevance: Relevance, pdf: bool) -> None:
        if response.url in self.known:
            return
        limit = self.order.max_new_pages
        if not limit or self.new < limit:  # responses in flight may arrive after the limit
            self.known.add(response.url)
            entry: SitemapEntry = {
                "url": response.url,
                "title": response.meta["page_title"],
                "content_type": "pdf" if pdf else "html",
                "discovered_from": response.meta.get("discovered_from"),
                "relevance": relevance,
                "status_code": response.status,
            }
            self.entries.append(entry)
            self.new += 1
        if limit and self.new >= limit:
            raise CloseSpider("new_page_limit")


def _content_type(response: Response) -> str:
    return (response.headers.get("Content-Type") or b"").decode("latin-1")


class FilterMiddleware:
    """Drops a request the rules refuse, redirect targets included, before it is made.

    It runs before the robots.txt check, so no other host is even asked for its robots.txt.
    """

    def __init__(self, rules: CrawlRules, seen: Seen) -> None:
        self.rules = rules
        self.seen = seen

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        spider = crawler.spider
        assert isinstance(spider, SiteSpider)
        return cls(spider.order.rules, spider.seen)

    def process_request(self, request: scrapy.Request) -> None:
        if request.meta.get("is_robotstxt_request"):
            return
        reason = drop_reason(self.rules, request.url, request.meta.get("link_text", ""))
        if reason:
            self.seen.dropped[reason] = None
            raise IgnoreRequest(reason)


class RelevanceMiddleware:
    """Sets `meta["relevance"]` and `meta["page_title"]` on each response, after decompression
    and redirects. The model is asked only at threshold "high", about new pages the rules
    leave undecided; a failed call means "low"."""

    def __init__(
        self,
        rules: CrawlRules,
        threshold: str,
        llm: LLMClient | None,
        known: set[str],
        seen: Seen,
    ) -> None:
        self.rules = rules
        self.llm = llm if threshold == "high" else None
        self.known = known
        self.seen = seen

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        spider = crawler.spider
        assert isinstance(spider, SiteSpider)
        order = spider.order
        return cls(order.rules, order.threshold, spider.llm, spider.known, spider.seen)

    async def process_response(self, request: scrapy.Request, response: Response) -> Response:
        if request.meta.get("is_robotstxt_request"):
            return response
        if response.status >= 400:
            self.seen.errors[f"HTTP {response.status}"] = None
        elif response.status < 300:
            self.seen.fetched += 1
        request.meta["relevance"], request.meta["page_title"] = await self._label(response)
        return response

    def process_exception(self, request: scrapy.Request, exception: Exception) -> None:
        if not isinstance(exception, IgnoreRequest):
            self.seen.failures[type(exception).__name__] = None

    async def _label(self, response: Response) -> tuple[Relevance, str]:
        url, content_type = response.url, _content_type(response)
        body = response.text if isinstance(response, TextResponse) else ""
        label, title = classify(
            self.rules,
            url=url,
            status=response.status,
            content_type=content_type,
            body_text=body,
        )
        if label is not None:
            return label, title
        if self.llm is None or url in self.known:
            return "low", title
        prompt = fill_prompt(self.rules, url=url, content_type=content_type, body_text=body)
        if prompt is None:
            return "low", title
        try:
            reply = await asyncio.wait_for(
                self.llm.generate(
                    [Message("user", prompt)],
                    purpose=Purpose.REVIEW,
                    temperature=0,
                    max_output_tokens=_LABEL_TOKENS,
                ),
                _LLM_TIMEOUT_S,
            )
            words = reply.text.upper()
            clear = any(word in words for word in ("HIGH", "LOW", "SKIP"))
            if not words.strip() or (reply.finish_reason == "length" and not clear):
                raise ValueError(f"no label in the reply (finish_reason {reply.finish_reason!r})")
        except Exception as exc:
            log.warning("crawl.label_failed", "Keeping the page as low", url=url, error=repr(exc))
            return "low", title
        return parse_label(reply.text), title


def _stop_pdf_bodies(headers: Any, request: scrapy.Request) -> None:
    """A PDF is judged by its name, so its body is not downloaded."""
    content_type = (headers.get("Content-Type") or b"").decode("latin-1")
    if is_pdf(request.url, content_type) and not headers.get("Content-Encoding"):
        raise StopDownload(fail=False)


def _scrapy_settings(order: CrawlOrder) -> dict[str, Any]:
    return {
        "USER_AGENT": order.user_agent,
        "LOG_INSTALL_ROOT_HANDLER": False,  # ours is installed
        "ROBOTSTXT_OBEY": True,
        "AUTOTHROTTLE_ENABLED": order.delay_s > 0,
        "AUTOTHROTTLE_START_DELAY": 0.5,
        "AUTOTHROTTLE_MAX_DELAY": 5.0,
        "AUTOTHROTTLE_TARGET_CONCURRENCY": 2.0,
        "CONCURRENT_REQUESTS": order.concurrency,
        "CONCURRENT_REQUESTS_PER_DOMAIN": order.concurrency,
        "DOWNLOAD_DELAY": order.delay_s,
        # Scrapy's own default knows IPv4 only, which some networks carry many times slower.
        "DNS_RESOLVER": "scrapy.resolver.CachingHostnameResolver",
        "DOWNLOAD_TIMEOUT": order.timeout_s,
        "DOWNLOAD_MAXSIZE": _MAX_BYTES,
        "DEPTH_LIMIT": order.max_depth,
        "CLOSESPIDER_PAGECOUNT": order.max_pages,
        # Breadth first, so that a page limit covers the top of the site evenly.
        "DEPTH_PRIORITY": 1,
        "SCHEDULER_DISK_QUEUE": "scrapy.squeues.PickleFifoDiskQueue",
        "SCHEDULER_MEMORY_QUEUE": "scrapy.squeues.FifoMemoryQueue",
        "TELNETCONSOLE_ENABLED": False,
        "REMOTE_CONTROL_ENABLED": False,  # an HTTP server that runs any code sent to it
        "HTTPCACHE_ENABLED": False,
        "DOWNLOADER_MIDDLEWARES": {
            FilterMiddleware: 90,  # robots.txt is 100
            RelevanceMiddleware: 585,  # below decompression (590) and redirects (600)
        },
    }


def _why_nothing(seen: Seen, forbidden: bool) -> str:
    if forbidden:
        return "robots.txt forbids crawling"
    if seen.errors:
        return f"the site answered only with errors ({', '.join(seen.errors)})"
    if seen.failures:
        return f"the site could not be reached ({', '.join(seen.failures)})"
    if seen.dropped:
        return f"the crawl rules dropped every URL ({', '.join(seen.dropped)})"
    return "no response arrived"


def run(order: CrawlOrder) -> int:
    """Crawl, then write the sitemap if pages were added; how many were.

    Blocks until the crawl ends, and can be called once in a process.
    """
    deps = None
    if order.threshold == "high" and order.rules.classify_prompt:
        from lynxlib.deps import Settings, build_deps

        deps = build_deps(Settings())
        configure_logging(order.log_level)  # building them set up logging from the environment
    process = AsyncCrawlerProcess(_scrapy_settings(order))
    logging.getLogger("scrapy").setLevel(order.log_level)  # Scrapy lowers it to DEBUG
    crawler = process.create_crawler(SiteSpider)

    async def close_deps() -> None:  # in the crawl's loop, so that usage rows are saved
        if deps:
            await deps.aclose()

    crawler.signals.connect(close_deps, signal=signals.spider_closed)
    crawler.signals.connect(_stop_pdf_bodies, signal=signals.headers_received)
    task = process.crawl(crawler, order, deps.llm if deps else None)
    process.start(install_signal_handlers=False)  # an interrupt just ends the child
    task.result()  # a crawl that could not start raises here
    spider = crawler.spider
    assert isinstance(spider, SiteSpider)
    assert crawler.stats
    if not spider.seen.fetched:
        forbidden = bool(crawler.stats.get_value("robotstxt/forbidden"))
        raise CrawlError(f"Not one page was fetched: {_why_nothing(spider.seen, forbidden)}")
    if spider.new:
        write_sitemap(order.sitemap, spider.entries)
    return spider.new
