"""Mechanical pagination check: load page 2 for real and see that it shows different records.

Everything is fetched through the session, so only the allowed hosts are reached.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from lynxlib.agent.findings import Findings
from lynxlib.agent.page import unsafe_control
from lynxlib.core.log import get_logger

if TYPE_CHECKING:
    from playwright.async_api import Frame, Page

    from lynxlib.agent.session import BrowserSession

log = get_logger("agent")

SAMPLE_CHARS = 1500
OFFSET_PLACEHOLDER = "{offset}"  # for an offset inside another parameter's value
CARD_WAIT_MS = 10_000
CLICK_TIMEOUT_MS = 5_000


@dataclass
class PaginationCheck:
    verified: bool
    evidence: str
    first_page_count: int | None
    sample: str


def _get(obj: Any, path: str) -> Any:
    """Dotted lookup ("data.results", "0.title"); "" returns obj."""
    for part in [p for p in path.split(".") if p]:
        if isinstance(obj, dict):
            obj = obj.get(part)
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return None
    return obj


def _with_param(url: str, name: str, value: int) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != name]
    query.append((name, str(value)))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _second_value(f: Findings, first_count: int) -> int:
    p = f.pagination
    if p.kind == "offset_param":
        return p.start + (p.page_size or first_count or 10)
    return p.start + 1


async def raw_html(session: BrowserSession, url: str) -> str | None:
    """The server-rendered HTML of `url` (no JavaScript), or None when it can't be fetched."""
    try:
        return (await session.fetch(url)).text
    except Exception:  # advisory only: the raw-HTML count is then missing
        return None


def raw_count(html: str, selector: str) -> int:
    """How many elements `selector` matches in raw HTML; 0 for an unusable selector."""
    try:
        return len(BeautifulSoup(html, "lxml").select(selector))
    except Exception:
        return 0


def embedded_items(html: str, f: Findings) -> list[Any]:
    """Records embedded as JSON in the page (see `HtmlFindings.embedded`)."""
    emb = f.html.embedded or {}
    marker = emb.get("marker") or ""
    at = html.find(marker) if marker else -1
    if at < 0:
        return []
    try:
        data, _ = json.JSONDecoder().raw_decode(html, at + len(marker))
        data = json.loads(data) if isinstance(data, str) else data  # JSON.parse("...")
    except ValueError:
        return []
    items = _get(data, emb.get("items_path", ""))
    return items if isinstance(items, list) else []


def _differs(a: list[str], b: list[str]) -> bool:
    """Both pages show records and page 2's differ (an empty page 1 proves nothing)."""
    return bool(a) and bool(b) and set(b) != set(a)


async def _fetch_api(session: BrowserSession, f: Findings, value: int | None) -> list[Any]:
    api, p = f.api, f.pagination
    assert api.endpoint is not None
    url, body, headers = api.endpoint, dict(api.post_body or {}), dict(api.headers)
    if api.token_url:
        token = json.loads((await session.fetch(api.token_url, headers=headers)).text)
        headers["Authorization"] = f"Bearer {token['access_token']}"
    if value is not None and p.param:
        if p.param == OFFSET_PLACEHOLDER:
            url = url.replace(OFFSET_PLACEHOLDER, str(value))
        elif p.in_body:
            body[p.param] = value
        else:
            url = _with_param(url, p.param, value)
    if api.method == "POST" and api.form:
        form = {k: str(v) for k, v in body.items()}
        answer = await session.fetch(url, method="POST", headers=headers, form=form)
    elif api.method == "POST":
        answer = await session.fetch(url, method="POST", headers=headers, json=body)
    else:
        answer = await session.fetch(url, headers=headers)
    items = _get(json.loads(answer.text), api.items_path)
    return items if isinstance(items, list) else []


async def _check_api(session: BrowserSession, f: Findings) -> PaginationCheck:
    p = f.pagination
    first = await _fetch_api(session, f, p.start if p.param else None)
    sample = json.dumps(first[:2], ensure_ascii=False)[:SAMPLE_CHARS]
    if p.kind in (None, "none"):
        return PaginationCheck(False, "no pagination recorded", len(first), sample)
    if p.kind not in ("page_param", "offset_param") or not p.param:
        evidence = f"api pagination kind {p.kind} not checkable"
        return PaginationCheck(False, evidence, len(first), sample)
    second = await _fetch_api(session, f, _second_value(f, len(first)))
    key = f.api.title_key or ""
    ok = _differs([str(_get(i, key)) for i in first], [str(_get(i, key)) for i in second])
    evidence = f"page1={len(first)} items, page2={len(second)} items, different={ok}"
    return PaginationCheck(ok, evidence, len(first), sample)


def _cards(html: str, f: Findings) -> list[str]:
    if f.html.embedded:
        key = f.html.embedded.get("title_key", "title")
        return [str(_get(i, key)) for i in embedded_items(html, f)]
    title = f.html.title_selector or ""
    out = []
    for card in BeautifulSoup(html, "lxml").select(f.html.card_selector or "*"):
        el = card.select_one(title) if title and title != "." else card
        out.append(" ".join((el or card).get_text(" ").split())[:120])
    return out


async def _check_html(session: BrowserSession, f: Findings, url: str) -> PaginationCheck:
    p = f.pagination
    html = (await session.fetch(url)).text
    # parsing a large page takes long enough to hold up everything else
    first = await asyncio.to_thread(_cards, html, f)
    soup = await asyncio.to_thread(BeautifulSoup, html, "lxml")
    if f.html.embedded:
        sample = json.dumps(embedded_items(html, f)[:2], ensure_ascii=False)
    else:
        sample = "\n".join(str(c) for c in soup.select(f.html.card_selector or "*")[:2])
    sample = sample[:SAMPLE_CHARS]
    if p.kind in (None, "none"):
        return PaginationCheck(False, "no pagination recorded", len(first), sample)
    if p.kind == "next_link":
        link = soup.select_one(p.next_selector or "a[rel=next]")
        href = link.get("href") if link else None
        if not isinstance(href, str):
            return PaginationCheck(False, "next link not found on page 1", len(first), sample)
        second_url = urljoin(url, href)
    else:
        second_url = _with_param(url, p.param or "page", _second_value(f, len(first)))
    second = await asyncio.to_thread(_cards, (await session.fetch(second_url)).text, f)
    ok = _differs(first, second)
    evidence = f"page1={len(first)} cards, page2={len(second)} cards at {second_url}, "
    return PaginationCheck(ok, f"{evidence}different={ok}", len(first), sample)


def _target(page: Page, f: Findings) -> Page | Frame:
    want = f.html.frame_url_contains
    return next((fr for fr in page.frames if want and want in fr.url), page)


async def _open(session: BrowserSession, page: Page, f: Findings, url: str) -> None:
    from playwright.async_api import Error as PlaywrightError

    if not session.allows(url):
        raise ValueError(f"not an allowed host: {url[:200]}")
    await page.goto(url, wait_until="domcontentloaded")
    if not session.allows(page.url):
        raise ValueError(f"the page led off the allowed hosts, to {page.url[:200]}")
    # pages that render in the browser show cards well after domcontentloaded
    with contextlib.suppress(PlaywrightError):
        await _target(page, f).wait_for_selector(f.html.card_selector or "*", timeout=CARD_WAIT_MS)


async def _titles(page: Page, f: Findings) -> list[str]:
    titles: list[str] = await _target(page, f).eval_on_selector_all(
        f.html.card_selector or "*",
        "els => els.map(e => (e.innerText || '').trim().slice(0, 120))",
    )
    return titles


async def _check_browser(
    session: BrowserSession, f: Findings, url: str, wait_ms: int
) -> PaginationCheck:
    p = f.pagination
    page = await session.context.new_page()
    try:
        await _open(session, page, f, url)
        await page.wait_for_timeout(wait_ms // 2)
        first = await _titles(page, f)
        sample = "\n".join(first[:2])[:SAMPLE_CHARS]
        if p.kind in (None, "none"):
            return PaginationCheck(False, "no pagination recorded", len(first), sample)
        if p.kind == "load_more":
            button = await _target(page, f).query_selector(p.load_more_selector or "button")
            if button is None:
                return PaginationCheck(False, "load-more control not found", len(first), sample)
            if reason := await unsafe_control(button):
                evidence = f"load_more_selector refused: {reason}"
                return PaginationCheck(False, evidence, len(first), sample)
            await button.click(timeout=CLICK_TIMEOUT_MS)
        elif p.kind == "infinite_scroll":
            await page.mouse.wheel(0, 20000)
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        else:
            second_url = _with_param(url, p.param or "page", _second_value(f, len(first)))
            await _open(session, page, f, second_url)
        await page.wait_for_timeout(wait_ms)
        if not session.allows(page.url):
            return PaginationCheck(False, "it led off the allowed hosts", len(first), sample)
        second = await _titles(page, f)
        if p.kind in ("load_more", "infinite_scroll"):
            ok = 0 < len(first) < len(second)
            evidence = f"cards before={len(first)}, after={len(second)}, grew={ok}"
        else:
            ok = _differs(first, second)
            evidence = f"page1={len(first)} cards, page2={len(second)} cards, different={ok}"
        return PaginationCheck(ok, evidence, len(first), sample)
    finally:
        for other in session.context.pages:  # the check's page, and any it opened
            if other is not session.page:
                await other.close()


async def check_pagination(
    session: BrowserSession, f: Findings, wait_ms: int = 1500
) -> PaginationCheck:
    """Run the check that matches the recorded strategy and pagination kind."""
    try:
        if f.strategy == "api" and f.api.endpoint:
            return await _check_api(session, f)
        if not f.listing_url or not (f.html.card_selector or f.html.embedded):
            return PaginationCheck(
                False, "listing_url and card_selector are needed first", None, ""
            )
        if f.strategy == "html" and f.pagination.kind not in ("load_more", "infinite_scroll"):
            return await _check_html(session, f, f.listing_url)
        return await _check_browser(session, f, f.listing_url, wait_ms)
    except Exception as exc:  # the model gets the reason and can fix its findings
        log.info("agent.verify_error", "Pagination check failed", error=str(exc)[:200])
        evidence = f"check failed: {type(exc).__name__}: {str(exc)[:200]}"
        return PaginationCheck(False, evidence, None, "")
