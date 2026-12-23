"""Deterministic checks of the records a script returned, and of where their links lead."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from lynxlib.agent.findings import Findings
from lynxlib.agent.session import CHALLENGE_RE, BrowserSession
from lynxlib.agent.settings import AgentSettings
from lynxlib.agent.task import ScrapeTask
from lynxlib.core.log import get_logger
from lynxlib.fetch import is_allowed_host
from lynxlib.records.record import InvalidRecord, RecordType, RecordTypeError, normalized

if TYPE_CHECKING:
    from playwright.async_api import Page

log = get_logger("agent")

BAD_TITLE_RATIO = 0.01
GONE_STATUSES = frozenset({404, 410})
POLL_S = 0.5
LINKS_TIMEOUT_S = 180.0  # for the whole link check
# The session records what pages request for a task; here nothing reads that.
_NO_TASK = ScrapeTask(noun="record", plural="records", fields=(), title_keys=(), url_keys=())
LinkVerdict = Literal["ok", "dead", "unknown"]


@dataclass
class CheckReport:
    ok: bool
    failures: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)  # worth knowing, never a rejection


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _refused(
    records: list[dict[str, Any]], kind: RecordType, defaults: Mapping[str, str], now: datetime
) -> dict[str, int]:
    """How many records a sync could not store, by reason."""
    reasons: dict[str, int] = {}
    for raw in records:
        try:
            normalized(kind, raw, defaults, now)
        except RecordTypeError:  # the app's fault, which no other script would mend
            raise
        except Exception as exc:
            reason = exc.reason if isinstance(exc, InvalidRecord) else "normalize_error"
            reasons[reason] = reasons.get(reason, 0) + 1
    return reasons


def check_records(
    records: list[dict[str, Any]],
    f: Findings,
    task: ScrapeTask,
    kind: RecordType,
    defaults: Mapping[str, str],
    settings: AgentSettings,
    now: datetime,
) -> CheckReport:
    """Whether the records are fit to accept the script; the site's own total is only a note."""
    fails: list[str] = []
    notes: list[str] = []
    total = len(records)
    stats: dict[str, Any] = {"total": total}
    if total == 0:
        return CheckReport(False, ["no records returned"], stats)
    no_title = sum(1 for r in records if not _str(r.get("title")))
    urls = [_str(r.get("url")) for r in records]
    no_url = sum(1 for u in urls if not u)
    absolute = [u for u in urls if u.startswith(("http://", "https://"))]
    relative = [u for u in urls if u and not u.startswith(("http://", "https://"))]
    off_host = [u for u in absolute if not is_allowed_host(u, f.allowed_domains)]
    dup = (total - len(set(urls))) / total
    low, high = settings.scrape_title_min, settings.scrape_title_max
    bad_len = sum(1 for r in records if (t := _str(r.get("title"))) and not low <= len(t) <= high)
    stats.update(unique_urls=len(set(urls)), dup_ratio=round(dup, 3), bad_title_length=bad_len)
    if no_title:
        fails.append(f"{no_title} of {total} records have no title")
    if no_url:
        fails.append(f"{no_url} of {total} records have no url")
    if relative:
        fails.append(f"{len(relative)} urls are not absolute http(s), e.g. {relative[0][:80]}")
    if off_host:
        fails.append(f"{len(off_host)} urls are off the allowed hosts, e.g. {off_host[0][:80]}")
    if dup > settings.scrape_max_dup_ratio:
        fails.append(f"duplicate url ratio {dup:.2f} exceeds {settings.scrape_max_dup_ratio}")
    if bad_len:
        message = f"{bad_len} titles outside length {low}-{high}"
        # a stray few are not worth losing a script over
        (fails if bad_len > total * BAD_TITLE_RATIO else notes).append(message)

    reasons = _refused(records, kind, defaults, now)
    invalid = sum(reasons.values())
    stats.update(invalid=invalid, invalid_reasons=reasons)
    if invalid / total > settings.scrape_max_invalid_ratio:
        fails.append(f"{invalid} of {total} records cannot be stored: {reasons}")

    # detail pages are extras: records without them beat no records
    wanted = dict.fromkeys(f.detail.field_selectors)
    if (f.detail.page or f.detail.api_url) and task.text_field:
        wanted[task.text_field] = None
    for name in wanted:
        ratio = sum(1 for r in records if r.get(name) not in (None, "", [], {})) / total
        stats[f"fill_{name}"] = round(ratio, 3)
        if ratio < settings.scrape_detail_fill_ratio:
            notes.append(
                f"detail field {name} filled in {ratio:.2f} of records, "
                f"want {settings.scrape_detail_fill_ratio}"
            )

    p = f.pagination
    first = p.first_page_count
    # a first page shorter than a full page was the whole list
    whole_list = bool(first and p.page_size and first < p.page_size)
    if (
        p.kind not in (None, "none")
        and p.verified
        and first is not None
        and total <= first
        and not whole_list
    ):
        fails.append(f"pagination not reached: {total} records, first page alone had {first}")
    shown = f.displayed_count
    if shown and first and total < shown / 2 and total <= 2 * first:
        fails.append(
            f"only {total} of the {shown} {task.plural} the site shows were scraped: "
            "pagination stops after the first pages"
        )
    elif shown is not None and shown != total:
        notes.append(f"site displays {shown} {task.plural} but the script returned {total}")
    if task.review:
        notes += task.review(records)
    return CheckReport(not fails, fails, stats, notes)


def shows_title(title: str, text: str) -> bool:
    """True when at least half of the title's words are on the page, as sites restyle titles."""
    page = text.casefold()
    words = [w for w in re.findall(r"\w+", title.casefold()) if len(w) > 2] or [title.casefold()]
    return 2 * sum(w in page for w in words) >= len(words)


def sample_links(records: list[dict[str, Any]], n: int) -> list[tuple[str, str]]:
    """Up to n (title, url) pairs spread across the records."""
    usable = [(str(r["title"]), str(r["url"])) for r in records if r.get("title") and r.get("url")]
    return [usable[i * len(usable) // n] for i in range(n)] if len(usable) > n else usable


async def _shown_text(page: Page) -> str:
    from playwright.async_api import Error as PlaywrightError

    parts: list[str] = []
    with contextlib.suppress(PlaywrightError):  # raised while the page is still navigating
        parts.append(await page.title())
    for frame in page.frames:  # some sites show the record in an embedded board
        with contextlib.suppress(PlaywrightError):
            parts.append(await frame.inner_text("body", timeout=1_000))
    return "\n".join(parts).strip()


async def _check_link(
    page: Page, title: str, url: str, settings: AgentSettings
) -> tuple[LinkVerdict, str]:
    from playwright.async_api import Error as PlaywrightError

    try:
        response = await page.goto(url, wait_until="domcontentloaded")
    except PlaywrightError as e:
        return "unknown", f"did not load: {e}"[:200]
    status = response.status if response else None
    if status in GONE_STATUSES:
        return "dead", f"HTTP {status}"
    if status is None or status >= 400:
        return "unknown", f"HTTP {status}"
    # single-page sites render the record, or their own error page, a while after the load event
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.crawl_link_wait_s
    while True:
        text = await _shown_text(page)
        if shows_title(title, text):
            return "ok", "shows the record"
        if loop.time() >= deadline:
            break
        await asyncio.sleep(POLL_S)
    if not text or CHALLENGE_RE.search(text):
        return "unknown", "blank page or a bot check"
    return "dead", f"the title is not on the page, which ended up at {page.url[:120]}"


async def check_links(
    records: list[dict[str, Any]],
    mode: str,
    settings: AgentSettings,
    allowed_hosts: Sequence[str],
) -> CheckReport:
    """Open a few of the records' links; stop as soon as one is not dead.

    Only a sample in which every link is dead rejects a script. A site that blocks the check or
    renders blank proves nothing, so that only adds a note.
    """
    from playwright.async_api import Error as PlaywrightError

    dead: list[str] = []
    try:
        async with asyncio.timeout(LINKS_TIMEOUT_S):
            async with BrowserSession.launch(
                "headed" if mode == "headed" else "headless", _NO_TASK, settings, allowed_hosts
            ) as session:
                for title, url in sample_links(records, settings.crawl_link_samples):
                    verdict, why = await _check_link(session.page, title, url, settings)
                    log.info("agent.link", "Link checked", verdict=verdict, why=why)
                    if verdict == "ok":
                        return CheckReport(True, stats={"links": "ok"})
                    if verdict == "unknown":
                        note = f"links not confirmed: {url[:120]} ({why})"
                        return CheckReport(True, stats={"links": "unknown"}, notes=[note])
                    dead.append(f"{url[:120]} ({why})")
    except (PlaywrightError, OSError, TimeoutError) as e:  # never lose a script to the check
        note = f"links not checked: {str(e) or 'out of time'}"[:300]
        return CheckReport(True, stats={"links": "unknown"}, notes=[note])
    if not dead:
        return CheckReport(True, stats={"links": "none"})
    failure = (
        f"none of the {len(dead)} links tried opens its record, so the urls are built wrong; "
        f"use the link form the site's own listing uses. Tried: {dead}"
    )
    return CheckReport(False, [failure], {"links": "dead"})
