"""A guarded Chromium to explore one site with, and the check made before exploring it.

All the browser fetches goes through the script kit's proxy, which refuses addresses that are
not public. Its pages are navigated, and `BrowserSession.fetch` reaches, the allowed hosts only.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import re
import sys
import tempfile
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, Self
from urllib.parse import urljoin, urlsplit

from lynxlib.agent.network import NetworkLog
from lynxlib.agent.page import visible_text_len
from lynxlib.agent.settings import AgentSettings
from lynxlib.agent.task import ScrapeTask
from lynxlib.core.errors import ConfigError
from lynxlib.core.log import get_logger
from lynxlib.fetch import FetchError, UnreachableError, host_of, is_allowed_host
from lynxlib.scripts.browser import CHROMIUM_ARGS, WEB_SCHEMES, proxy_options, refusal
from lynxlib.scripts.executor import inherited_env, remove_folder, remove_stale
from lynxlib.scripts.proxy import WEB_PORTS, Proxy

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Request, Route

log = get_logger("agent")

Mode = Literal["headless", "headed"]
FOLDER_PREFIX = "lynx-chrome-"
MAX_HOSTS = 3  # allowed hosts, those the preflight finds included
MAX_REDIRECTS = 10
PREFLIGHT_TIMEOUT_S = 120.0  # for one mode: a page can keep its own reading waiting for ever
MAX_CONNECTION_BYTES = 50_000_000  # through the proxy, of one connection
FETCH_MAX_BYTES = 5_000_000  # of a body `fetch` gives back
MOVE_S = 0.5  # for a navigation the page started itself to arrive
CHALLENGE_RE = re.compile(
    r"verify you are human|are you a robot|checking your browser|access denied|unusual traffic"
    r"|enable javascript and cookies",
    re.I,
)
CAPTCHA_SRC = ("recaptcha", "hcaptcha", "challenges.cloudflare.com", "turnstile")
LOGIN_RE = re.compile(r"sign[\s-]?in|log[\s-]?in", re.I)
ESCALATING = frozenset({"http_403", "http_429", "http_503", "challenge", "captcha", "thin_page"})


async def _finish[T](task: asyncio.Future[T]) -> T:
    """The task's result. A cancellation waits until the task has ended."""
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled:
        if not task.cancelled():
            task.exception()  # seen, if it failed
        raise cancelled
    return task.result()


class VirtualDisplay:
    """Xvfb on a randomly chosen free display number.

    Not `-displayfd`: when several Xvfb servers start at once some die with "Cannot write
    display number". Instead pick a number, wait for its socket, and retry on another.
    """

    ATTEMPTS = 8
    START_TIMEOUT_S = 10.0
    SOCKET_DIR = "/tmp/.X11-unix"  # noqa: S108 - fixed by the X11 protocol

    def __init__(self, width: int, height: int) -> None:
        self.width, self.height = width, height
        self.display = ""
        self._proc: asyncio.subprocess.Process | None = None

    async def _start(self, number: int) -> bool:
        try:
            self._proc = await asyncio.create_subprocess_exec(
                "Xvfb",
                f":{number}",
                "-screen",
                "0",
                f"{self.width}x{self.height}x24",
                "-noreset",  # else a client arriving as the last one leaves can fail
                "-nolisten",
                "tcp",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=inherited_env(),
            )
        except FileNotFoundError as e:
            raise ConfigError("a headed browser without a display needs Xvfb") from e
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.START_TIMEOUT_S
        socket = Path(self.SOCKET_DIR, f"X{number}")
        while self._proc.returncode is None and loop.time() < deadline:
            if socket.exists():  # noqa: ASYNC240 - a local socket's name
                await asyncio.sleep(0.1)  # still alive a moment after listening: it started
                return self._proc.returncode is None
            await asyncio.sleep(0.05)
        return False

    async def __aenter__(self) -> Self:
        rng = random.SystemRandom()
        try:
            for _ in range(self.ATTEMPTS):
                number = rng.randint(100, 30000)  # a taken one fails fast and is retried
                if await self._start(number):
                    self.display = f":{number}"
                    return self
                await self._stop()
                await asyncio.sleep(rng.uniform(0.05, 0.3))
        except BaseException:
            await self._stop()
            raise
        raise RuntimeError(f"Xvfb did not start after {self.ATTEMPTS} attempts")

    async def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()

    async def __aexit__(self, *exc: object) -> None:
        await self._stop()


@dataclass
class Fetched:
    status: int
    text: str


class BrowserSession:
    """An open browser, made by `launch` or `preflight`; `close` it, or `async with` it.

    `allowed_hosts` may be added to: they bound where pages are navigated and what `fetch`
    reaches. A port other than 80 and 443 opens only on the hosts given at launch.
    """

    context: BrowserContext
    page: Page

    def __init__(
        self,
        mode: Mode,
        task: ScrapeTask,
        settings: AgentSettings,
        allowed_hosts: Sequence[str],
    ) -> None:
        self.mode: Mode = mode
        self.settings = settings
        self.allowed_hosts = list(allowed_hosts)
        self.log = NetworkLog(task, settings)
        self._resources = contextlib.AsyncExitStack()
        self._closing: asyncio.Task[object] | None = None

    @classmethod
    @contextlib.asynccontextmanager
    async def launch(
        cls,
        mode: Mode,
        task: ScrapeTask,
        settings: AgentSettings,
        allowed_hosts: Sequence[str],
    ) -> AsyncIterator[BrowserSession]:
        async with await cls._open(mode, task, settings, allowed_hosts) as session:
            yield session

    @classmethod
    async def _open(
        cls,
        mode: Mode,
        task: ScrapeTask,
        settings: AgentSettings,
        allowed_hosts: Sequence[str],
    ) -> BrowserSession:
        session = cls(mode, task, settings, allowed_hosts)
        # Never cancelled halfway: what Playwright is still starting could not be closed.
        starting = asyncio.create_task(session._start())
        try:
            await _finish(starting)
        except asyncio.CancelledError:
            await session.close()
            raise
        return session

    async def _start(self) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as e:
            raise ConfigError(
                "a browser needs Playwright: run `uv sync --extra browser`, "
                "then `uv run playwright install chromium`"
            ) from e
        s = self.settings
        stack = self._resources  # undone last first
        try:
            await asyncio.to_thread(remove_stale, FOLDER_PREFIX)
            folder = tempfile.mkdtemp(prefix=FOLDER_PREFIX)
            stack.push_async_callback(asyncio.to_thread, remove_folder, Path(folder))
            env: dict[str, str | float | bool] = dict(inherited_env())
            env["TEMP"] = env["TMP"] = env["TMPDIR"] = folder
            if (
                self.mode == "headed"
                and sys.platform == "linux"
                and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
            ):
                screen = VirtualDisplay(s.crawl_viewport_width, s.crawl_viewport_height)
                env["DISPLAY"] = (await stack.enter_async_context(screen)).display
            proxy = await stack.enter_async_context(
                Proxy(self.allowed_hosts, s.sdk_private_hosts, max_bytes=MAX_CONNECTION_BYTES)
            )
            playwright = await async_playwright().start()
            stack.push_async_callback(playwright.stop)
            self.context = await playwright.chromium.launch_persistent_context(
                user_data_dir=folder,
                channel="chromium",
                headless=self.mode == "headless",
                viewport={"width": s.crawl_viewport_width, "height": s.crawl_viewport_height},
                args=list(CHROMIUM_ARGS),
                proxy=proxy_options(f"127.0.0.1:{proxy.port}"),
                env=env,
                accept_downloads=False,
                service_workers="block",  # their requests would not meet the route rule
            )
            stack.push_async_callback(self._close_context)
            self.context.set_default_navigation_timeout(s.crawl_nav_timeout_s * 1000)
            await self.context.route("**/*", self._route)  # every page, popups included
            self.log.attach(self.context)
            pages = self.context.pages
            self.page = pages[0] if pages else await self.context.new_page()
        except BaseException:
            await self.close()
            raise

    async def _route(self, route: Route, request: Request) -> None:
        from playwright.async_api import Error as PlaywrightError

        with contextlib.suppress(PlaywrightError):  # the page or the browser is closing
            if error := refusal(request, self.allowed_hosts):
                await route.abort(error)
            else:
                await route.continue_()

    async def _close_context(self) -> None:
        from playwright.async_api import Error as PlaywrightError

        with contextlib.suppress(PlaywrightError):
            await self.context.close()

    async def close(self) -> None:
        """Close the browser and remove all it left; safe to call again."""
        if self._closing is None:
            self._closing = asyncio.create_task(self._resources.__aexit__(None, None, None))
        await _finish(self._closing)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, et: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.close()

    def allows(self, url: str) -> bool:
        """Whether `url` is a web address on an allowed host."""
        try:
            scheme = urlsplit(url).scheme.lower()
        except ValueError:
            return False
        return scheme in WEB_SCHEMES and is_allowed_host(url, self.allowed_hosts)

    async def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        json: Any = None,
        form: dict[str, str] | None = None,
    ) -> Fetched:
        """Request `url` with the browser's cookies, through its proxy, on the allowed hosts only,
        redirects included. FetchError off those hosts. What the proxy cannot or will not open
        answers 502 with no text; UnreachableError when the request itself fails."""
        from playwright.async_api import Error as PlaywrightError

        for _ in range(MAX_REDIRECTS + 1):
            if not self.allows(url):
                raise FetchError(f"domain not allowed: {host_of(url)} for {url}")
            try:
                # redirects are followed here: the route rule does not see these requests
                response = await self.context.request.fetch(
                    url,
                    method=method,
                    headers=headers,
                    data=json,
                    form=dict(form) if form is not None else None,
                    max_redirects=0,
                    timeout=self.settings.crawl_nav_timeout_s * 1000,
                )
                try:
                    status, location = response.status, response.headers.get("location")
                    if status not in (301, 302, 303, 307, 308) or not location:
                        body = (await response.body())[:FETCH_MAX_BYTES]
                        return Fetched(status, body.decode(errors="replace"))
                finally:
                    await response.dispose()
            except PlaywrightError as e:
                raise UnreachableError(str(e).splitlines()[0]) from e
            url = urljoin(url, location)
            if status in (301, 302, 303) and method.upper() != "HEAD":
                method, json, form = "GET", None, None
        raise FetchError(f"too many redirects at {url}")


@dataclass
class Preflight:
    ok: bool
    mode: Mode
    status: int | None
    final_url: str
    title: str
    text_chars: int
    block_reason: str | None
    escalated: bool = False
    ats_hosts: list[str] = field(default_factory=list)  # of the page's visible frames
    waited_for_fill: bool = False


_PAGE_FACTS_JS = """() => ({
  visibleFrames: [...document.querySelectorAll('iframe')]
    .filter(f => f.src && f.offsetWidth * f.offsetHeight > 0
      && f.checkVisibility({checkVisibilityCSS: true}))
    .map(f => f.src),
  password: [...document.querySelectorAll('input[type=password]')]
    .some(i => i.offsetParent !== null),
  headings: [...document.querySelectorAll('h1,h2')].map(h => h.innerText).join(' | '),
  text: document.body ? document.body.innerText : '',
})"""


def _is_captcha(src: str) -> bool:
    return any(k in src.lower() for k in CAPTCHA_SRC)


async def _read(page: Page, settings: AgentSettings, res: Preflight) -> tuple[dict[str, Any], int]:
    """The facts of the page and the length of its text, once a thin page has had time to fill."""
    from playwright.async_api import Error as PlaywrightError

    res.title = await page.title()
    facts: dict[str, Any] = await page.evaluate(_PAGE_FACTS_JS)
    text_chars = await visible_text_len(page)
    thin = settings.crawl_thin_text_chars
    if text_chars < thin and not CHALLENGE_RE.search(facts["text"]):
        res.waited_for_fill = True
        # slow single-page sites render long after domcontentloaded
        with contextlib.suppress(PlaywrightError):
            await page.wait_for_load_state("networkidle", timeout=10_000)
        text_chars = await visible_text_len(page)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + settings.crawl_fill_wait_s
        while text_chars < thin and loop.time() < deadline:
            await asyncio.sleep(0.25)
            text_chars = await visible_text_len(page)
        facts = await page.evaluate(_PAGE_FACTS_JS)
    return facts, text_chars


async def _check(session: BrowserSession, url: str) -> tuple[Preflight, list[str]]:
    """The verdict on the entry page, and the URLs of the frames it shows."""
    from playwright.async_api import Error as PlaywrightError

    page, settings = session.page, session.settings
    res = Preflight(False, session.mode, None, url, "", 0, None)
    frames: list[str] = []

    def fail(reason: str) -> tuple[Preflight, list[str]]:
        res.block_reason = reason
        return res, frames

    try:
        resp = await page.goto(url, wait_until="domcontentloaded")
    except PlaywrightError as e:
        message = str(e)
        if "Download is starting" in message or "ERR_ABORTED" in message:
            return fail("pdf_only")
        log.info("preflight.nav_error", "Navigation failed", error=message[:200])
        return fail("unreachable")
    res.final_url = page.url
    if resp is not None:
        res.status = resp.status
        if "application/pdf" in resp.headers.get("content-type", ""):
            return fail("pdf_only")
        if resp.status in (403, 429, 503):
            return fail(f"http_{resp.status}")

    try:
        facts, text_chars = await _read(page, settings, res)
    except PlaywrightError:  # the page moved on by itself: read where it went
        try:
            # the reading fails before Playwright has heard of the new document
            await asyncio.sleep(MOVE_S)
            await page.wait_for_load_state("domcontentloaded")
            facts, text_chars = await _read(page, settings, res)
        except PlaywrightError as e:
            log.info("preflight.nav_error", "The page could not be read", error=str(e)[:200])
            return fail("unreachable")
    res.final_url = page.url
    if CHALLENGE_RE.search(facts["text"]):
        return fail("challenge")
    thin = settings.crawl_thin_text_chars
    res.text_chars = text_chars
    # a CAPTCHA blocks only when it is visible and the page shows little else; hidden or
    # invisible reCAPTCHA frames sit on many working sites
    if text_chars < thin * 5 and any(_is_captcha(src) for src in facts["visibleFrames"]):
        return fail("captcha")
    frames = [
        src
        for src in facts["visibleFrames"]
        if urlsplit(src).scheme in WEB_SCHEMES and not _is_captcha(src)
    ]
    here = host_of(res.final_url)
    res.ats_hosts = list(dict.fromkeys(h for src in frames if (h := host_of(src)) and h != here))
    if (
        facts["password"]
        and (LOGIN_RE.search(res.final_url) or LOGIN_RE.search(facts["headings"]))
        and text_chars < thin * 5
    ):
        return fail("login_required")
    if text_chars < thin:
        return fail("thin_page")
    res.ok = True
    return res, frames


def _join(session: BrowserSession, hosts: Sequence[str]) -> list[str]:
    """Add to the allowed hosts, up to `MAX_HOSTS` in all; the ones added."""
    added: list[str] = []
    for host in hosts:
        if len(session.allowed_hosts) >= MAX_HOSTS:
            break
        if host and not is_allowed_host(f"//{host}", session.allowed_hosts):
            session.allowed_hosts.append(host)
            added.append(host)
    return added


def _port(url: str) -> int | None:
    try:
        return urlsplit(url).port
    except ValueError:
        return None


async def _attempt(
    url: str, mode: Mode, task: ScrapeTask, settings: AgentSettings
) -> tuple[Preflight, BrowserSession]:
    session = await BrowserSession._open(mode, task, settings, [host_of(url)])
    try:
        result, frames = await _check(session, url)
        if result.final_url != url and result.ok:
            _join(session, [host_of(result.final_url)])  # the address moved there
        added = _join(session, result.ats_hosts)
        # The proxy took the hosts it opens other ports on at launch: start over with them.
        if any(host_of(f) in added and _port(f) not in (None, *WEB_PORTS) for f in frames):
            hosts = session.allowed_hosts
            await session.close()
            session = await BrowserSession._open(mode, task, settings, hosts)
            result, _ = await _check(session, url)
    except BaseException:
        await session.close()
        raise
    return result, session


async def preflight(
    url: str, task: ScrapeTask, settings: AgentSettings, *, start_mode: Mode = "headless"
) -> tuple[Preflight, BrowserSession | None]:
    """Check the entry URL, going from headless to headed on signs of blocking. When the page
    is fit to explore, the session that opened it is returned open: close it."""
    modes: list[Mode] = ["headless", "headed"] if start_mode == "headless" else ["headed"]
    for tier, mode in enumerate(modes):
        try:
            async with asyncio.timeout(PREFLIGHT_TIMEOUT_S):
                result, session = await _attempt(url, mode, task, settings)
        except TimeoutError:  # the attempt has closed its browser
            log.info("preflight.blocked", "Preflight ran out of time", url=url, mode=mode)
            return Preflight(False, mode, None, url, "", 0, "unreachable", tier > 0), None
        result.escalated = tier > 0
        if result.ok:
            log.info("preflight.ok", "Preflight passed", url=url, mode=mode)
            return result, session
        await session.close()
        log.info(
            "preflight.blocked", "Preflight failed", url=url, mode=mode, reason=result.block_reason
        )
        if result.block_reason not in ESCALATING:
            break
    return result, None
