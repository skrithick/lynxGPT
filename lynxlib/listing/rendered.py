"""A pool of rendered pages, for sites whose lists are filled in by JavaScript.

A page gives its HTML, its frames and the JSON it loaded, repeats one of its own requests, and
presses what brings more items. So a list can be found once in the browser and then read over
plain HTTP where the site allows it, which is far faster than clicking. Playwright is imported
on first use.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from typing import TYPE_CHECKING, Any

from lynxlib.core.errors import ConfigError
from lynxlib.core.log import get_logger
from lynxlib.documents.dom import FULL_TEXT_CHARS, is_bot_check
from lynxlib.documents.embedded import walk
from lynxlib.fetch import BlockedError, FetchError, HttpError, UnreachableError
from lynxlib.fetch.urls import registrable_domain, split_url
from lynxlib.listing.source import PageSource, Reply
from lynxlib.scripts.browser import CHROMIUM_ARGS, WEB_SCHEMES, proxy_options, refusal
from lynxlib.scripts.executor import inherited_env
from lynxlib.scripts.proxy import Proxy

if TYPE_CHECKING:
    from playwright.async_api import (
        Browser,
        BrowserContext,
        Page,
        Playwright,
        Request,
        Response,
        Route,
    )

log = get_logger("listing")

NAV_TIMEOUT_MS = 30_000
ACTION_TIMEOUT_MS = 10_000
CLOSE_S = 10.0
MAX_REPLY_BYTES = 25_000_000
MAX_REPLIES = 150  # kept of one page, the newest
MAX_REQUESTS = 2_000
_KEPT_HEADERS = re.compile(r"content-type|authorization|x-(?!client-data)[\w-]+|api-?key|apikey")

# Clicks the control that brings more items, or scrolls. Returns what it did.
_MORE_JS = r"""([page, skip, nouns]) => {
  const text = e => (e.innerText || e.value || e.getAttribute('aria-label') || '')
    .replace(/\s+/g, ' ').trim();
  const usable = e => e.getClientRects().length && !e.disabled
    && e.getAttribute('aria-disabled') !== 'true' && !/\bdisabled\b/.test(e.className)
    && !e.closest('header,footer,form,aside,[role=dialog]');
  const all = [...document.querySelectorAll('button,a,[role=button],input[type=button],li,span')]
    .filter(usable);
  const press = all.filter(e => !/^(LI|SPAN)$/.test(e.tagName));
  const more = new RegExp('^(load|show|view|see) (\\d+ )?more( (' + nouns + '))?$'
    + '|^(show|view|see) all( (' + nouns + '))?$|^more (' + nouns + ')$|^load more', 'i');
  const next = e => /^(next( page)?\W*|[›»>→])$/i.test(text(e))
    || /\bnext\b/i.test(e.getAttribute('aria-label') || '')
    || /\bnext\b/i.test(e.getAttribute('rel') || '');
  const pager = e => e.closest('[class*=pag i],[aria-label*=pag i],[role=navigation]');
  const found = [...new Set([
    ...press.filter(e => more.test(text(e))),
    ...press.filter(next),
    ...all.filter(e => text(e) === String(page + 1) && pager(e) && !e.querySelector('a,button')),
  ])];
  window.scrollTo(0, document.body.scrollHeight);
  for (const e of document.querySelectorAll('div,ul,section'))
    if (e.scrollHeight > e.clientHeight + 200 && e.clientHeight > 200
        && /auto|scroll/.test(getComputedStyle(e).overflowY)) e.scrollTop = e.scrollHeight;
  const e = found[skip];
  if (!e) return null;
  e.click();
  return text(e).slice(0, 40) || 'control';
}"""

_FETCH_JS = """async ([url, method, body, headers]) => {
  const stop = AbortSignal.timeout(20000);
  const r = await fetch(url, {method, body, headers, credentials: 'include', signal: stop});
  return [r.status, await r.text()];
}"""


def _first_line(exc: BaseException) -> str:
    return (str(exc).splitlines() or [type(exc).__name__])[0][:200]


class RenderedPage:
    """One browser page, from `PagePool.page`, with the JSON `replies` and the addresses of the
    `requests` it made since it was last opened."""

    def __init__(
        self, page: Page, url: str, may_open: Callable[[str], bool] | None, nouns: str
    ) -> None:
        self.replies: list[Reply] = []
        self.requests: list[str] = []
        self._page = page
        self._may_open = may_open
        self._nouns = nouns
        self._sites = [registrable_domain(url)]  # where the main frame may go
        self._tasks: set[asyncio.Task[None]] = set()
        self._pending: set[Request] = set()  # asked for and not answered yet
        page.on("request", self._on_request)
        page.on("requestfinished", self._on_answer)
        page.on("requestfailed", self._on_answer)
        page.on("response", self._on_response)
        # Popups are closed: everything this reads happens in one page.
        page.context.on("page", lambda popup: self._spawn(self._close(popup)))

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _close(popup: Page) -> None:
        from playwright.async_api import Error as PlaywrightError

        with contextlib.suppress(PlaywrightError):
            await popup.close()

    async def _route(self, route: Route, request: Request) -> None:
        from playwright.async_api import Error as PlaywrightError

        error = refusal(request, self._sites)
        if error == "blockedbyclient" and self._may_open and self._may_open(request.url):
            error = None
        with contextlib.suppress(PlaywrightError):  # the page may be gone by now
            if error:
                await route.abort(error)
            else:
                await route.continue_()

    def _on_request(self, request: Request) -> None:
        if request.resource_type in ("xhr", "fetch", "script", "document"):
            self._pending.add(request)

    # Not `set.discard` itself: older versions of Playwright take no built-in as a handler.
    def _on_answer(self, request: Request) -> None:
        self._pending.discard(request)

    def _on_response(self, response: Response) -> None:
        kind = response.request.resource_type
        if kind not in ("xhr", "fetch", "document", "script"):
            return
        if len(self.requests) < MAX_REQUESTS:
            self.requests.append(response.url)
        if kind != "script" and response.ok:
            self._spawn(self._read(response))

    async def _read(self, response: Response) -> None:
        """Keep the reply if it is JSON that holds a list of objects or a long text."""
        from playwright.async_api import Error as PlaywrightError

        with contextlib.suppress(PlaywrightError, ValueError, RecursionError):
            size = response.headers.get("content-length", "0")
            if size.isdecimal() and int(size) > MAX_REPLY_BYTES:
                return
            body = await response.body()
            if body.lstrip()[:1] not in (b"{", b"[") or len(body) > MAX_REPLY_BYTES:
                return
            data = json.loads(body)
            listed = any(isinstance(v, dict) and p and p[-1] == "*" for p, v in walk(data))
            if not listed and len(body) < FULL_TEXT_CHARS:
                return
            request = response.request
            headers = {k: v for k, v in request.headers.items() if _KEPT_HEADERS.fullmatch(k)}
            sent = request.post_data
            self.replies.append(Reply(response.url, request.method, sent, data, headers))
            del self.replies[:-MAX_REPLIES]

    async def open(self, url: str) -> None:
        """Go to a page and let it settle. Raises the `FetchError` that a plain request would."""
        from playwright.async_api import Error as PlaywrightError

        if split_url(url)[0].scheme.lower() not in WEB_SCHEMES:
            raise UnreachableError(f"not a web address: {url}")
        self.replies.clear()
        self.requests.clear()
        self._pending.clear()
        self._sites.append(registrable_domain(url))
        try:
            response = await self._page.goto(url, wait_until="domcontentloaded")
        except PlaywrightError as exc:
            raise UnreachableError(f"{_first_line(exc)} for {url}") from exc
        # A redirect, which the route rule does not see, may have moved the site elsewhere.
        self._sites.append(registrable_domain(self._page.url))
        status = response.status if response else 200
        if status in (401, 403, 429):
            raise BlockedError(f"HTTP {status} for {url}", status)
        if status >= 500:
            raise UnreachableError(f"HTTP {status} for {url}", status)
        if status >= 400:
            raise HttpError(f"HTTP {status} for {url}", status)
        await self.settle()

    async def settle(self, limit_s: float = 6.0) -> None:
        """Wait until the page has asked for nothing for a moment. Playwright's own "networkidle"
        comes only once a page, not after each click."""
        loop = asyncio.get_running_loop()
        deadline, quiet = loop.time() + limit_s, 0
        while quiet < 4 and loop.time() < deadline:
            await asyncio.sleep(0.1)
            quiet = 0 if self._pending or self._tasks else quiet + 1

    async def frames(self) -> list[PageSource]:
        """The page, first, and every frame inside it, as they are now, each with all replies.
        `BlockedError` when it is a check for robots."""
        from playwright.async_api import Error as PlaywrightError

        out = []
        for frame in self._page.frames:
            if frame is not self._page.main_frame and not frame.url.startswith("http"):
                continue
            try:
                html = await asyncio.wait_for(frame.content(), 10)
            except (PlaywrightError, TimeoutError):  # navigating, or gone
                continue
            out.append(PageSource(frame.url, html, list(self.replies)))
        if not out:
            raise UnreachableError(f"the page at {self._page.url} went away")
        if is_bot_check(out[0].html):
            raise BlockedError(f"bot check at {self._page.url}")
        return out

    async def fetch(self, reply: Reply) -> Any:
        """The JSON that the reply's request gets now, sent by the page with its own cookies."""
        from playwright.async_api import Error as PlaywrightError

        args = [reply.url, reply.method, reply.body, reply.headers]
        try:
            status, text = await asyncio.wait_for(self._page.evaluate(_FETCH_JS, args), 25)
            if status >= 400:
                raise HttpError(f"HTTP {status} for {reply.url}", status)
            return json.loads(text)
        except (PlaywrightError, TimeoutError, ValueError) as exc:
            raise FetchError(f"{_first_line(exc)} for {reply.url}") from exc

    async def more(self, page: int, skip: int) -> str | None:
        """Scroll down and press a control for more items: "load more", "next" or the number
        after `page`, passing over the first `skip` found. Its label, or None without one."""
        from playwright.async_api import Error as PlaywrightError

        try:
            did: str | None = await self._page.evaluate(_MORE_JS, [page, skip, self._nouns])
        except PlaywrightError:  # the press opened another page
            did = "navigation"
        await self.settle(4.0)
        return did


class PagePool:
    """One Chromium, started on first use and again when it died, for `parallel` pages at a time.

    All a page fetches goes through a proxy that refuses addresses that are not public, but for
    the exact host names in `private_hosts`.
    """

    def __init__(
        self,
        *,
        parallel: int,
        user_agent: str,
        locale: str | None = None,
        private_hosts: Sequence[str] = (),
    ) -> None:
        self._slots = asyncio.Semaphore(parallel)
        self._user_agent = user_agent
        self._locale = locale
        self._private = private_hosts
        self._starting = asyncio.Lock()
        self._driver: Playwright | None = None
        self._browser: Browser | None = None

    async def _launched(self) -> Browser:
        try:
            from playwright.async_api import Error as PlaywrightError
            from playwright.async_api import async_playwright
        except ImportError as e:
            raise ConfigError(
                "a browser needs Playwright: run `uv sync --extra browser`, "
                "then `uv run playwright install chromium`"
            ) from e
        async with self._starting:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            await self._stop()  # what a crash left behind
            self._driver = await async_playwright().start()
            env: dict[str, str | float | bool] = dict(inherited_env())
            for sandbox in (True, False):
                try:
                    self._browser = await self._driver.chromium.launch(
                        # /dev/shm is 64 MB in Docker.
                        args=[*CHROMIUM_ARGS, "--disable-dev-shm-usage"],
                        chromium_sandbox=sandbox,
                        env=env,
                        # A closed port: each page brings a proxy of its own, and what
                        # Chromium asks for outside of them goes nowhere.
                        proxy=proxy_options("127.0.0.1:9"),
                    )
                    break
                except PlaywrightError as exc:
                    if not sandbox:
                        raise ConfigError(f"Chromium did not start: {_first_line(exc)}") from exc
                    # A container without user namespaces can't have it.
                    log.warning("browser.no_sandbox", "Starting Chromium without its sandbox")
            assert self._browser is not None
            return self._browser

    @contextlib.asynccontextmanager
    async def page(
        self, url: str, *, may_open: Callable[[str], bool] | None = None, nouns: str = ""
    ) -> AsyncIterator[RenderedPage]:
        """A new page for the site at `url`, still to be opened, once there is room for it.

        It stays on the registered domains it is sent to, and on the addresses `may_open` accepts.
        Ports other than 80 and 443 are open on the domain of `url` only. `nouns` is a regular
        expression of what the items are called, as in "show all events": `events?|dates`.
        """
        async with self._slots:
            browser = await self._launched()
            from playwright.async_api import Error as PlaywrightError

            async with Proxy([registrable_domain(url)], self._private) as proxy:
                context: BrowserContext | None = None
                try:
                    context = await browser.new_context(
                        user_agent=self._user_agent,
                        viewport={"width": 1366, "height": 900},
                        locale=self._locale,
                        accept_downloads=False,
                        service_workers="block",  # their requests can't be seen
                        proxy=proxy_options(f"127.0.0.1:{proxy.port}"),
                    )
                    context.set_default_navigation_timeout(NAV_TIMEOUT_MS)
                    context.set_default_timeout(ACTION_TIMEOUT_MS)
                    page = RenderedPage(await context.new_page(), url, may_open, nouns)
                    await context.route("**/*", page._route)
                    yield page
                except PlaywrightError as exc:  # the browser died, or the page did
                    raise UnreachableError(f"browser: {_first_line(exc)} for {url}") from exc
                finally:
                    if context is not None:
                        with contextlib.suppress(PlaywrightError, TimeoutError):
                            await asyncio.wait_for(context.close(), CLOSE_S)

    async def _stop(self) -> None:
        browser, driver = self._browser, self._driver
        self._browser = self._driver = None
        if driver is None:
            return
        from playwright.async_api import Error as PlaywrightError

        with contextlib.suppress(PlaywrightError, TimeoutError):
            if browser is not None:
                await asyncio.wait_for(browser.close(), CLOSE_S)
        with contextlib.suppress(PlaywrightError, TimeoutError):
            await asyncio.wait_for(driver.stop(), CLOSE_S)

    async def aclose(self) -> None:
        """Close the browser; safe to call again, or when none was started."""
        async with self._starting:
            await self._stop()
