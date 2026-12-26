"""Ask for a site's script with what one look at the site showed, and try what comes back.

For a model that works on its own, such as a coding agent that takes requests from elsewhere
(`lynxlib.agent.handoff`): `request_text` has the page, the JSON the page asked for, why simpler
ways failed and the script contract. `try_script` runs the answer and says what is wrong with it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from bs4 import BeautifulSoup, Comment, Tag

from lynxlib.agent.generate import DATA_RULE, as_data, record_keys, script_reference
from lynxlib.agent.task import ScrapeTask
from lynxlib.core.log import get_logger
from lynxlib.listing.source import PageSource, Reply
from lynxlib.scripts.executor import ExecResult, run_source
from lynxlib.scripts.guard import check_source, pin_meta, read_meta
from lynxlib.scripts.settings import ScriptSettings

log = get_logger("agent")

MAX_HTML_CHARS = 40_000
MAX_DATA_CHARS = 10_000  # of one script's data in the page
MAX_REPLIES = 8
MAX_REPLY_CHARS = 5_000
MAX_REQUESTS_CHARS = 80_000
MAX_REPORT_CHARS = 5_000
MAX_SCRIPT_CHARS = 40_000
SIBLINGS_SHOWN = 3
_NOISE = "style, svg, noscript, iframe[src='about:blank'], link, meta, template, nav, footer"
_KEPT_ATTRS = re.compile(r"^(?:id|class|href|src|name|type|value|role|action|method|data-.*)$")


@dataclass(frozen=True)
class Tried:
    source: str  # with its META set
    result: ExecResult
    problem: str | None  # None: it works

    def report(self) -> str:
        """What is wrong, with a sample of the records, for whoever is to correct the script."""
        sample = json.dumps(_sample(self.result.records), ensure_ascii=False, default=str)
        return f"{self.problem}\n\n{len(self.result.records)} records: {sample}"[:MAX_REPORT_CHARS]


def _signature(tag: Tag) -> tuple[str, str]:
    return tag.name, " ".join(tag.get_attribute_list("class")[:1] or [""])


def _sample(value: Any, depth: int = 0) -> Any:
    """A JSON value cut down to its shape and a few examples."""
    if isinstance(value, str):
        return value if len(value) <= 200 else f"{value[:200]}...({len(value)} characters)"
    if depth > 8 and isinstance(value, dict | list):
        return "..."
    if isinstance(value, list):
        kept = [_sample(v, depth + 1) for v in value[:2]]
        return [*kept, f"...({len(value)} items)"] if len(value) > 2 else kept
    if isinstance(value, dict):
        kept_keys = {str(k): _sample(v, depth + 1) for k, v in list(value.items())[:60]}
        return kept_keys | ({"...": f"{len(value)} keys"} if len(value) > 60 else {})
    return value


def _shorten(script: str) -> str:
    """The data in a script by its shape, which its first characters often don't show."""
    try:
        return json.dumps(_sample(json.loads(script)), ensure_ascii=False)[:MAX_DATA_CHARS]
    except (ValueError, RecursionError):
        return script if len(script) <= 1_500 else f"{script[:1_500]}...({len(script)} characters)"


def _trim_html(html: str, words: Sequence[str]) -> str:
    """A page without what says nothing about its records, and only a few of each run of items."""
    telling = re.compile("|".join(map(re.escape, words)), re.I)
    soup = BeautifulSoup(html, "lxml")
    for tag in soup.select(_NOISE):
        tag.decompose()
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    for script in soup.find_all("script"):
        text = script.string or ""
        # Code says little, but a page's data is often in a script.
        data = script.get("type") in ("application/json", "application/ld+json")
        if script.get("src") or not (data or telling.search(text)):
            script.decompose()
        else:
            script.string = _shorten(text)
    for tag in soup.find_all(True):
        for name, value in list(tag.attrs.items()):
            text = " ".join(value) if isinstance(value, list) else str(value)
            if not _KEPT_ATTRS.match(name) or text.startswith("data:"):
                del tag[name]
            elif len(text) > 200:
                tag[name] = text[:200]
    for parent in soup.find_all(True):
        run: list[Tag] = []
        for child in [*parent.find_all(True, recursive=False), None]:
            if child is not None and (not run or _signature(child) == _signature(run[0])):
                run.append(child)
                continue
            for extra in run[SIBLINGS_SHOWN:-1]:
                extra.decompose()
            if len(run) > SIBLINGS_SHOWN + 1:
                run[SIBLINGS_SHOWN - 1].insert_after(f" [{len(run) - SIBLINGS_SHOWN - 1} more] ")
            run = [child] if child is not None else []
    text = re.sub(r"\s+", " ", str(soup.body or soup))
    return text if len(text) <= MAX_HTML_CHARS else f"{text[:MAX_HTML_CHARS]}..."


def _describe(reply: Reply) -> str:
    sample = json.dumps(_sample(reply.data), ensure_ascii=False, default=str)
    lines = [f"{reply.method} {reply.url[:1_000]}"]
    if reply.headers:
        lines.append(f"headers: {json.dumps(reply.headers)[:1_000]}")
    if reply.body:
        lines.append(f"body: {reply.body[:2_000]}")
    return "\n".join([*lines, f"reply: {sample[:MAX_REPLY_CHARS]}"])


def _by_size(reply: Reply) -> int:
    return -len(json.dumps(reply.data, default=str))


def _system(task: ScrapeTask, testing: str) -> str:
    return (
        f"You write standalone Python scripts that scrape the {task.plural} a site lists. The "
        f"library in the reference is not installed where you are, so {testing}. "
        "Follow the script contract and use only what the reference names. Never invent data.\n"
        f"Each {task.noun} is a dict with these keys: {', '.join(record_keys(task))}.\n"
        + (f"{task.rules}\n" if task.rules else "")
        + f"{DATA_RULE} The same holds for pages you fetch."
    )


def request_text(
    task: ScrapeTask,
    name: str,
    url: str,
    seen: PageSource,
    failures: Sequence[str],
    *,
    deliver: str,
    words: Sequence[str] = (),
    failed: Tried | None = None,
    testing: str = "you can't run the script",
) -> str:
    """All a model needs to write the script for the site at `url`, up to some 45,000 tokens.

    `seen` is what a browser got there, `failures` say why no simpler way worked, `deliver` where
    the script goes, and `failed` is an earlier try to correct. `words`, besides the task's noun,
    tell which of the page's own scripts may hold records. `testing` says what the model can do
    instead of running the script itself, if `deliver` offers it a way. Parsing takes a while: use
    a thread.
    """
    # The list of records is nearly always among the largest replies.
    replies = sorted(seen.replies, key=_by_size)[:MAX_REPLIES]
    requests = "\n\n".join(_describe(r) for r in replies) or "none"
    page = _trim_html(seen.html, [task.noun, *words]) if seen.html.strip() else "not available"
    before = ""
    if failed:
        before = f"""
# The last try

This script was run and is not good enough. Find the cause and correct it.
{as_data(failed.source, MAX_SCRIPT_CHARS)}

What came out:
{as_data(failed.report(), MAX_REPORT_CHARS)}
"""
    return f"""{_system(task, testing)}

Write a scraper that returns every one of the {task.plural} listed on this site.

Name: {name}
Site: {url}

Simpler ways of reading it failed:
{as_data(chr(10).join(failures), MAX_REPORT_CHARS)}

How to go about it:
1. Look at what the browser saw, below. Prefer a JSON API that lists the {task.plural}, then plain
   HTML, and a browser only if neither works. Read a page or two of the site, or search for the
   documentation of the platform behind it, only if the evidence isn't enough. A page you fetch may
   show less than the site really sends.
2. Get all pages of the list, and each {task.noun}'s details.
3. The script will be run as it is and its {task.plural} checked. Don't guess selectors or fields
   that you have not seen.

{deliver}
{before}
# Reference
{script_reference()}

# What the browser saw at {url}

The page after its scripts ran, shortened:
{as_data(page, MAX_HTML_CHARS + 3)}

JSON requests the page made, with shortened replies:
{as_data(requests, MAX_REQUESTS_CHARS)}
"""


async def try_script(
    script: str,
    url: str,
    *,
    slug: str,
    version: int,
    check: Callable[[ExecResult], str | None],
    settings: ScriptSettings,
    run: Callable[..., Awaitable[ExecResult]] = run_source,
) -> Tried:
    """Run a script that a model wrote for the site at `url`, if the guard lets it, and `check` its
    result: what is wrong with it, or None. The script names the hosts it may reach, but no bare
    public suffix."""
    source = pin_meta(script, slug=slug, version=version, sdk=1)
    if violations := check_source(source, check_hosts=True):
        result = ExecResult([], "guard_violation", "; ".join(violations), 0, "")
    else:
        result = await run(
            source,
            site_url=url,
            allowed_domains=read_meta(source)["allowed_domains"],
            mode="headless",
            settings=settings,
        )
    wrong = f"{result.error_kind}: {result.error}" if result.error_kind else check(result)
    found = len(result.records)
    log.info(
        "agent.script_tried", "A model's script was tried", url=url, records=found, problem=wrong
    )
    return Tried(source, result, wrong)
