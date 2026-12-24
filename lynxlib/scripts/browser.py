"""Lazily launched Chromium page with a navigation guard and scrolling helpers.

Playwright is imported on first use, so scripts that only call APIs need no browser.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from lynxlib.core.errors import ConfigError
from lynxlib.fetch import BlockedError, FetchError, UnreachableError, host_of, is_allowed_host
from lynxlib.scripts import barrier
from lynxlib.scripts.settings import ScriptSettings

if TYPE_CHECKING:
    from playwright.sync_api import Frame, Page, Playwright, ProxySettings, Request, Route

BLOCKED_RESOURCES = frozenset({"image", "media", "font"})
# Anything else is not fetched at all: `file:` above all.
SCHEMES = frozenset({"http", "https", "data", "blob", "about", "ws", "wss"})
WEB_SCHEMES = frozenset({"http", "https"})
# What a main frame may hold besides a page of an allowed host: nothing fetched elsewhere.
OWN_SCHEMES = frozenset({"about", "data", "blob", "chrome-error"})
# Nothing around the proxy: QUIC and WebRTC would send UDP past it.
CHROMIUM_ARGS = (
    "--disable-quic",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
)
IDLE_CAP_MS = 3000
CLICK_TIMEOUT_MS = 5000


def _top_level(request: Any) -> bool:
    try:
        return request.frame.parent_frame is None
    except Exception:  # a new window's first navigation has no frame yet
        return True


def proxy_options(proxy: str) -> ProxySettings:
    """Everything through `proxy` (host:port)."""
    # `<-loopback>` takes away Chromium's way around a proxy for this machine.
    return {"server": f"http://{proxy}", "bypass": "<-loopback>"}


def refusal(request: Any, allowed: Sequence[str]) -> str | None:
    """The route rule, for a request of either of Playwright's APIs: the error to abort it
    with, or None to let it go."""
    scheme = urlsplit(request.url).scheme.lower()
    if scheme not in SCHEMES or request.resource_type in BLOCKED_RESOURCES:
        return "failed"
    if (
        request.is_navigation_request()
        and _top_level(request)
        and not is_allowed_host(request.url, allowed)
    ):
        return "blockedbyclient"
    return None


class Browser:
    """With `proxy` (host:port), all the browser fetches goes through it, loopback included."""

    def __init__(
        self,
        mode: Literal["headless", "headed"],
        allowed: Sequence[str],
        settings: ScriptSettings,
        proxy: str | None = None,
    ) -> None:
        self._proxy = proxy
        self._mode = mode
        self._allowed = allowed
        self._s = settings
        self._pw: Playwright | None = None
        self._browser: Any = None
        self._page: Page | None = None

    @property
    def opened(self) -> bool:
        return self._page is not None

    @property
    def page(self) -> Page:
        if self._page is None:
            try:
                import playwright
                from playwright.sync_api import sync_playwright
            except ImportError as e:
                raise ConfigError(
                    "a browser needs Playwright: run `uv sync --extra browser`, "
                    "then `uv run playwright install chromium`"
                ) from e
            with barrier.starting_driver(os.path.join(*playwright.__path__, "driver")):
                self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(
                channel="chromium",
                headless=self._mode == "headless",
                args=list(CHROMIUM_ARGS),
                proxy=proxy_options(self._proxy) if self._proxy else None,
            )
            bctx = self._browser.new_context(
                viewport={
                    "width": self._s.crawl_viewport_width,
                    "height": self._s.crawl_viewport_height,
                }
            )
            bctx.route("**/*", self._route)  # every page of the context, popups included
            page: Page = bctx.new_page()
            page.set_default_navigation_timeout(self._s.crawl_nav_timeout_s * 1000)
            self._page = page
        return self._page

    def _route(self, route: Route, request: Request) -> None:
        if error := refusal(request, self._allowed):
            route.abort(error)
        else:
            route.continue_()

    def close(self) -> None:
        try:
            if self._browser is not None:
                self._browser.close()
        finally:
            if self._pw is not None:
                self._pw.stop()
            self._pw = self._browser = self._page = None

    def _check_place(self) -> None:
        """The page itself stays on its domains, however it came to be elsewhere."""
        url = self.page.url
        scheme = urlsplit(url).scheme.lower()
        if scheme in OWN_SCHEMES or (scheme in WEB_SCHEMES and is_allowed_host(url, self._allowed)):
            return
        raise FetchError(f"domain not allowed: {host_of(url)} for {url}")

    def _frame(self, url_contains: str) -> Frame | None:
        """The first iframe whose URL contains the string."""
        for frame in self.page.frames:
            if frame.parent_frame is not None and url_contains in frame.url:
                return frame
        return None

    def frame_url(self, url_contains: str) -> str | None:
        frame = self._frame(url_contains)
        self._check_place()
        return frame.url if frame else None

    def _wait_in_frame(self, selector: str, timeout_s: float, url_contains: str) -> bool:
        from playwright.sync_api import Error as PlaywrightError

        deadline = time.monotonic() + timeout_s
        found = False
        while not found:
            frame = self._frame(url_contains)  # it may be added late, or load anew
            if frame:
                with contextlib.suppress(PlaywrightError):
                    found = frame.locator(selector).first.is_visible()
            if found or time.monotonic() >= deadline:
                break
            self.page.wait_for_timeout(100)
        self._check_place()
        return found

    def wait_for(
        self, selector: str, timeout_s: float, frame_url_contains: str | None = None
    ) -> bool:
        if frame_url_contains:
            return self._wait_in_frame(selector, timeout_s, frame_url_contains)
        page = self.page
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        try:
            page.wait_for_selector(selector, timeout=timeout_s * 1000)
        except PlaywrightTimeoutError:
            self._check_place()
            return False
        self._check_place()
        return True

    def wait_for_text(self, chars: int, timeout_s: float) -> bool:
        page = self.page
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        try:
            page.wait_for_function(
                "n => document.body && document.body.innerText.length > n",
                arg=chars,
                timeout=timeout_s * 1000,
            )
        except PlaywrightTimeoutError:
            self._check_place()
            return False
        self._check_place()
        return True

    def goto(self, url: str) -> None:
        if not is_allowed_host(url, self._allowed):
            raise FetchError(f"domain not allowed: {host_of(url)} for {url}")
        if urlsplit(url).scheme.lower() not in WEB_SCHEMES:
            raise FetchError(f"not allowed: only http and https addresses, not {url}")
        page = self.page
        from playwright.sync_api import Error as PlaywrightError

        try:
            resp = page.goto(url, wait_until="domcontentloaded")
        except PlaywrightError as e:
            if "ERR_BLOCKED_BY_CLIENT" in str(e):
                raise FetchError(f"domain not allowed: {host_of(url)} for {url}") from e
            if "net::ERR_" in str(e):
                raise UnreachableError(str(e).splitlines()[0]) from e
            raise
        self._check_place()  # a redirect is followed without asking the route
        if resp is not None and resp.status in (401, 403, 429):
            raise BlockedError(f"blocked with HTTP {resp.status} for {url}", resp.status)
        if resp is not None and resp.status >= 500:  # not an empty list, nor a record's text
            raise UnreachableError(f"HTTP {resp.status} for {url}", resp.status)
        self._idle()
        self._check_place()

    def _idle(self) -> None:
        page = self.page
        from playwright.sync_api import Error as PlaywrightError

        with contextlib.suppress(PlaywrightError):
            page.wait_for_load_state("networkidle", timeout=IDLE_CAP_MS)

    def scroll_until_stable(
        self, max_rounds: int, pause_s: float, item_selector: str | None
    ) -> int:
        page = self.page
        self._check_place()

        def measure() -> int:
            if item_selector:
                return page.locator(item_selector).count()
            return int(page.evaluate("document.body.scrollHeight"))

        last, stable, rounds = measure(), 0, 0
        while rounds < max_rounds and stable < 2:
            rounds += 1
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(pause_s * 1000)
            now = measure()
            stable = stable + 1 if now <= last else 0
            last = max(last, now)
        self._check_place()
        return rounds

    def click_until_gone(self, selector: str, max_clicks: int, pause_s: float) -> int:
        page = self.page
        clicks = 0
        while clicks < max_clicks:
            self._check_place()
            loc = page.locator(selector).first
            # a "next" button may stay, disabled, on the last page
            if loc.count() == 0 or not loc.is_visible() or not loc.is_enabled():
                break
            loc.click(timeout=CLICK_TIMEOUT_MS)
            clicks += 1
            self._idle()
            page.wait_for_timeout(pause_s * 1000)
        self._check_place()
        return clicks

    def html(self, frame_url_contains: str | None) -> str:
        page = self.page
        content = None
        if frame_url_contains is None:
            content = page.content()
        elif frame := self._frame(frame_url_contains):
            frame.wait_for_load_state("domcontentloaded")
            content = frame.content()
        self._check_place()  # after the reading, so that the page cannot move in between
        if content is None:
            raise FetchError(f"no frame with url containing {frame_url_contains!r}")
        return content
