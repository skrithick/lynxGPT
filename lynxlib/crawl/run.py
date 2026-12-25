"""Run a crawl in a child process: Twisted's reactor cannot be started twice in one process.

Scrapy is not imported here; only the child loads it (see `__main__`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, SecretStr

from lynxlib.core.errors import LynxError
from lynxlib.core.log import scrub
from lynxlib.crawl.rules import CrawlRules
from lynxlib.crawl.sitemap import SitemapEntry, read_sitemap

if TYPE_CHECKING:
    from lynxlib.deps import Settings

RESULT_PREFIX = "LYNX_CRAWL_RESULT "  # marks the child's one answer on stdout
_TAIL_LINES = 20
_MESSAGE_CHARS = 500


class CrawlError(LynxError):
    code = "crawl"
    http_status = 502


@dataclass(frozen=True, slots=True)
class CrawlResult:
    pages: list[SitemapEntry]  # the whole sitemap, new pages last
    new: int


class CrawlOrder(BaseModel):
    """What the child reads from stdin. It holds no secrets."""

    rules: CrawlRules
    sitemap: Path
    max_pages: int  # 0: no limit
    max_new_pages: int  # 0: no limit
    max_depth: int
    delay_s: float
    concurrency: int
    timeout_s: float  # one request; a dead one holds up the end of the crawl
    threshold: Literal["low", "high"]
    user_agent: str
    log_level: str


async def crawl_site(
    rules: CrawlRules,
    settings: Settings,
    sitemap_path: Path,
    *,
    max_pages: int | None = None,
    max_new_pages: int = 0,
) -> CrawlResult:
    """Crawl one site and add the pages not yet known to its sitemap.

    Cancelling kills the crawl and leaves the sitemap as it was. At threshold "high" the child
    reads the model's settings from the environment and the env file, not from `settings`.
    """
    order = CrawlOrder(
        rules=rules,
        sitemap=await asyncio.to_thread(sitemap_path.resolve),
        max_pages=settings.crawl_max_pages if max_pages is None else max_pages,
        max_new_pages=max_new_pages,
        max_depth=settings.crawl_max_depth,
        delay_s=settings.crawl_delay_s,
        concurrency=settings.crawl_concurrency,
        timeout_s=settings.fetch_timeout_s,
        threshold=settings.crawl_threshold,
        user_agent=settings.fetch_user_agent,
        log_level=settings.log_level,
    )
    payload = order.model_dump_json()  # before there is a child to leave waiting
    # A thread of this crawl's own: crawls are long, and the default executor's are shared.
    thread = ThreadPoolExecutor(1, thread_name_prefix="lynx-crawl")
    child = _start()
    try:
        talk = asyncio.get_running_loop().run_in_executor(thread, _talk, child, payload)
        reply, tail = await asyncio.shield(talk)
    finally:
        if child.poll() is None:  # cancelled, or the thread failed
            child.kill()
        child.wait()
        thread.shutdown(wait=False)
    new = reply.get("new")
    if child.returncode != 0 or not isinstance(new, int):
        last = tail[-1] if tail else f"the crawler exited with code {child.returncode}"
        raise CrawlError(_redacted(str(reply.get("error") or last), settings))
    pages = await asyncio.to_thread(read_sitemap, order.sitemap)
    return CrawlResult(pages=pages, new=new)


def _start() -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "lynxlib.crawl"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        env=os.environ | {"PYTHONUTF8": "1"},
    )


def _talk(child: subprocess.Popen[str], order: str) -> tuple[dict[str, object], list[str]]:
    """Send the order and read both pipes until the child exits: its reply and last log lines."""
    assert child.stdin
    assert child.stdout
    assert child.stderr
    tail: deque[str] = deque(maxlen=_TAIL_LINES)
    logs = threading.Thread(target=_forward, args=(child.stderr, tail), daemon=True)
    logs.start()
    with contextlib.suppress(OSError):  # it died at once; its stderr says why
        child.stdin.write(order)
        child.stdin.close()
    reply: dict[str, object] = {}
    with child.stdout, child.stderr:
        for line in child.stdout:
            if line.startswith(RESULT_PREFIX):
                reply = json.loads(line.removeprefix(RESULT_PREFIX))
        logs.join()
    child.wait()
    return reply, list(tail)


def _forward(lines: Iterator[str], tail: deque[str]) -> None:
    for line in lines:
        if line.strip():
            tail.append(line.strip())
        if sys.stderr is not None:  # None under pythonw or a windowless service
            with contextlib.suppress(OSError, ValueError):  # keep draining if it is gone
                sys.stderr.write(line)


def _redacted(message: str, settings: Settings) -> str:
    """The child's error, without any key or password of ours, cut to size."""
    secrets = [*settings.llm_api_keys, *settings.llm_embed_api_keys, *settings.llm_alt_api_keys]
    secrets += [v.get_secret_value() for _, v in settings if isinstance(v, SecretStr)]
    for secret in secrets:
        if len(secret) >= 4:
            message = message.replace(secret, "***")
    return scrub(message)[:_MESSAGE_CHARS]
