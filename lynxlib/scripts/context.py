"""The Context handed to `scrape(ctx)`."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal

from bs4 import BeautifulSoup

from lynxlib.core.log import get_logger
from lynxlib.documents.parsers import clean_text
from lynxlib.fetch import Fetcher, FetchSettings, absolute_url
from lynxlib.scripts import barrier
from lynxlib.scripts.browser import Browser
from lynxlib.scripts.settings import ScriptSettings

if TYPE_CHECKING:
    from playwright.sync_api import Page

log = get_logger("scripts")

_HYDRATED = re.compile(r'JSON\.parse\("((?:[^"\\]|\\.)*)"\)')
_LONG_STRING = 80  # shorter strings in a page's data are labels, not prose
# Shorter "descriptions" in a page's structured data are teasers of about 300 characters.
MIN_DESCRIPTION_CHARS = 500
# A shuffling API can serve a page of repeats mid-list, so one such page isn't the end
REPEAT_PAGES_TO_STOP = 5
_NOT_CONTENT = ("script", "style", "nav", "header", "footer", "noscript")


def _strings(value: Any, *, at_keys: bool = True) -> Iterator[str]:
    """Every string inside a JSON value; without `at_keys`, not the type names and the like
    that JSON-LD keeps under "@type" and "@id"."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if at_keys or not key.startswith("@"):
                yield from _strings(item, at_keys=at_keys)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, at_keys=at_keys)


def _hydrated(html: str, *, at_keys: bool = True) -> list[str]:
    """The long strings in data a page's scripts hand to JSON.parse."""
    found: list[str] = []
    for m in _HYDRATED.finditer(html):
        try:
            data = json.loads(json.loads(f'"{m[1]}"'))
        except (ValueError, RecursionError):
            continue
        strings = _strings(data, at_keys=at_keys)
        found += [text for text in strings if len(text) >= _LONG_STRING]
    return found


def _as_html(text: str) -> str:
    """HTML that a page may have escaped once more to put it in its data."""
    return unescape(text) if "<" not in text and "&lt;" in text else text


def _parts_html(entry: Mapping[str, Any], fields: Sequence[str] | Mapping[str, str]) -> str:
    """The text of an entry's properties, each under its heading if it has one."""
    headings = fields if isinstance(fields, Mapping) else {}
    parts: list[str] = []
    for key in fields:
        strings = _strings(entry.get(key), at_keys=False)
        if texts := [_as_html(t) for t in strings if t.strip()]:
            parts += [f"<h3>{headings[key]}</h3>"] if headings.get(key) else []
            parts += [f"<div>{t}</div>" for t in texts]
    return "".join(parts)


class Context:
    def __init__(
        self,
        site_url: str,
        allowed_domains: list[str],
        mode: Literal["headless", "headed"],
        settings: ScriptSettings,
        *,
        proxy: str | None = None,
        known: Collection[str] = (),
        known_key: str = "id",
    ) -> None:
        """`known` holds the `known_key`s of the items whose details need not be fetched."""
        if barrier.armed():  # a script has been loaded: it gets one context, and makes none
            raise TypeError("Context is only for type hints; use the one passed to scrape()")
        self.site_url = site_url
        self.allowed_domains = tuple(allowed_domains)
        self.mode = mode
        # What the run reports; a script cannot name these.
        self.complete = True  # False once pages may have been left out
        self.details = self.details_failed = 0
        self._known = frozenset(known)
        self._known_key = known_key
        self._settings = settings
        self.http = Fetcher(
            FetchSettings(
                fetch_delay_s=settings.sdk_request_delay_s,
                fetch_per_host=settings.sdk_per_host,
                fetch_retries=settings.sdk_retries,
                fetch_timeout_s=settings.sdk_timeout_s,
                fetch_user_agent=settings.sdk_user_agent,
                fetch_verify_tls=True,
            ),
            allowed_domains=allowed_domains,
            trust_env=False,  # a system proxy would fetch what this checks
        )
        self._browser = Browser(mode, self.allowed_domains, settings, proxy)

    def __enter__(self) -> Context:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._browser.close()
        finally:
            self.http.close()

    def log(self, msg: str, **fields: Any) -> None:
        log.info("scripts.log", msg, **fields)

    @property
    def page(self) -> Page:
        return self._browser.page

    def goto(self, url: str) -> None:
        self._browser.goto(url)

    def scroll_until_stable(
        self, max_rounds: int = 30, pause_s: float = 0.6, item_selector: str | None = None
    ) -> int:
        return self._browser.scroll_until_stable(max_rounds, pause_s, item_selector)

    def click_until_gone(self, selector: str, max_clicks: int = 50, pause_s: float = 0.6) -> int:
        return self._browser.click_until_gone(selector, max_clicks, pause_s)

    def wait_for_items(
        self, selector: str, timeout_s: float = 15.0, frame_url_contains: str | None = None
    ) -> bool:
        """Wait for a JS page, or a frame of it, to show its items; False if it never does, as
        past the last page."""
        return self._browser.wait_for(selector, timeout_s, frame_url_contains)

    def frame_url(self, url_contains: str) -> str | None:
        """The URL of the first iframe whose URL contains the string: the base of its links."""
        return self._browser.frame_url(url_contains)

    def wait_for_text(self, chars: int = 1_500, timeout_s: float = 8.0) -> bool:
        """Wait for a JS page to fill in its text; False if it stays short, which some pages do."""
        return self._browser.wait_for_text(chars, timeout_s)

    def html(self, frame_url_contains: str | None = None) -> str:
        return self._browser.html(frame_url_contains)

    def soup(self, html: str) -> BeautifulSoup:
        return BeautifulSoup(html, "lxml")

    def abs_url(
        self, href: object, base: str | None = None, soup: BeautifulSoup | None = None
    ) -> str | None:
        if base is None:
            base = self._browser.page.url if self._browser.opened else self.site_url
        # a page's <base href> changes what its relative links mean
        tag = soup.select_one("base[href]") if soup is not None else None
        if tag is not None:
            base = absolute_url(base, str(tag["href"])) or base
        return absolute_url(base, href if isinstance(href, str) else None)

    def clean(self, text: object) -> str | None:
        return clean_text(text)

    def schema_data(self, html: str, schema_type: str) -> dict[str, Any]:
        """A page's schema.org data of one type as it stands, or {}."""
        for tag in self.soup(html).select('script[type="application/ld+json"]'):
            try:
                data = json.loads(tag.string or "", strict=False)
            except (ValueError, RecursionError):
                continue
            entries = data.get("@graph", data) if isinstance(data, dict) else data
            for entry in entries if isinstance(entries, list) else [entries]:
                if isinstance(entry, dict) and entry.get("@type") == schema_type:
                    return entry
        return {}

    def page_description(
        self,
        html: str,
        selector: str | None = None,
        *,
        schema_type: str,
        fields: Sequence[str] | Mapping[str, str],
        as_html: bool = False,
    ) -> str | None:
        """A detail page's text: from `selector`, its schema.org data, or the page itself.

        `schema_type` is the schema.org type the page describes and `fields` those of its
        properties that hold the text, joined in that order. With `as_html` the text keeps its
        markup, `selector` takes all it matches, and `fields` may give each property a heading.
        """
        if as_html:
            return self._description_html(html, selector, schema_type, fields)
        soup = self.soup(html)
        if selector and (el := soup.select_one(selector)):
            return clean_text(el.get_text(" "))
        for tag in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(tag.string or "")
            except ValueError:
                continue
            for entry in data if isinstance(data, list) else [data]:
                if isinstance(entry, dict) and entry.get("@type") == schema_type:
                    # some sites keep part of the text in a property of its own
                    parts = [entry.get(key) for key in fields]
                    text = clean_text(" ".join(_strings(parts)))
                    if text and len(text) >= MIN_DESCRIPTION_CHARS:
                        return text
        hydrated = clean_text(" ".join(_hydrated(html)))
        for tag in soup(_NOT_CONTENT):
            tag.decompose()
        body = soup.find("main") or soup.body
        text = clean_text(body.get_text(" ")) if body else None
        # some pages are empty until a script fills them in from this data
        return hydrated if hydrated and len(text or "") < MIN_DESCRIPTION_CHARS else text

    def _description_html(
        self,
        html: str,
        selector: str | None,
        schema_type: str,
        fields: Sequence[str] | Mapping[str, str],
    ) -> str | None:
        soup = self.soup(html)
        if selector and (found := soup.select(selector)):
            inner = {id(el) for outer in found for el in outer.select(selector)}
            return "".join(
                f"<div>{el.decode_contents()}</div>" for el in found if id(el) not in inner
            )
        described = _parts_html(self.schema_data(html, schema_type), fields)
        if len(clean_text(described) or "") >= MIN_DESCRIPTION_CHARS:
            return described
        for tag in soup([*_NOT_CONTENT, "template", "form"]):
            tag.decompose()
        body = soup.find("main") or soup.body
        text = body.decode_contents() if body else ""
        if len(clean_text(text) or "") >= MIN_DESCRIPTION_CHARS:
            return text
        # some pages are empty until a script fills them in from this data
        strings = dict.fromkeys(_as_html(t) for t in _hydrated(html, at_keys=False))
        hydrated = "".join(f"<div>{t}</div>" for t in strings)
        return hydrated or (text if clean_text(text) else described) or None

    def paginate(
        self,
        fetch_page: Callable[[int], list[dict[str, Any]]],
        start: int = 1,
        max_pages: int | None = None,
    ) -> list[dict[str, Any]]:
        limit = max_pages if max_pages is not None else self._settings.sdk_max_pages
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        repeats = 0
        for page_no in range(start, start + limit):
            items = fetch_page(page_no)
            if not items:
                break
            fresh = {
                key: item
                for item in items
                if (key := json.dumps(item, sort_keys=True, default=str)) not in seen
            }
            if fresh:
                repeats = 0
                out.extend(fresh.values())
                seen.update(fresh)
                continue
            # all repeats: a shuffle, or wrapped back to page 1 (some APIs do past the end)
            repeats += 1
            if repeats == REPEAT_PAGES_TO_STOP:
                break
        else:
            self.complete = False
        return out

    def _is_known(self, item: dict[str, Any]) -> bool:
        key = item.get(self._known_key)
        return key is not None and str(key) in self._known

    def fetch_details(
        self,
        items: list[dict[str, Any]],
        fetch: Callable[[dict[str, Any]], dict[str, Any] | None],
        workers: int | None = None,
        only: Callable[[dict[str, Any]], bool] | None = None,
    ) -> list[dict[str, Any]]:
        tried: list[bool] = []  # whether each fetch worked; lists are safe between threads

        def one(item: dict[str, Any]) -> dict[str, Any]:
            merged = dict(item)
            if self._is_known(item) or (only is not None and not only(item)):
                return merged
            try:
                extra = fetch(item)
                tried.append(True)
            except Exception as e:
                tried.append(False)
                log.warning("scripts.detail_failed", "detail fetch failed", error=repr(e))
                return merged
            for k, v in (extra or {}).items():
                if v is not None and v not in ("", [], {}):
                    merged[k] = v
            return merged

        n = workers or self._settings.sdk_detail_workers
        try:
            if n == 1:  # a browser page can't move between threads
                return [one(item) for item in items]
            with ThreadPoolExecutor(max_workers=max(1, n)) as pool:
                return list(pool.map(one, items))
        finally:
            self.details += len(tried)
            self.details_failed += tried.count(False)
