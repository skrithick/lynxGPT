"""The requests a site's pages make, and which responses are likely to list the records."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

from lynxlib.agent.settings import AgentSettings
from lynxlib.agent.task import ScrapeTask

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Response

MAX_ENTRIES = 300
MAX_BODY_BYTES = 3_000_000
MAX_KEPT_BYTES = 20_000_000  # of all the parsed bodies; the oldest are dropped
SETTLE_S = 5.0  # a response may be a stream that never ends
PAGE_PARAMS = frozenset(
    {
        "page", "offset", "start", "limit", "size", "per_page", "pagesize", "page_size", "cursor",
        "from", "skip", "count",
    }
)  # fmt: skip
PAGE_BODY_KEYS = frozenset(
    {
        "total", "count", "page", "pages", "next", "has_more", "hasmore", "cursor", "offset",
        "limit", "per_page", "totalcount",
    }
)  # fmt: skip


@dataclass
class NetEntry:
    index: int
    url: str
    method: str
    status: int
    resource_type: str
    content_type: str
    post_data: str | None = None
    size: int = 0
    json: Any = None


@dataclass(frozen=True)
class Candidate:
    index: int
    url: str
    method: str
    path: str
    count: int
    keys: list[str]
    score: int


def find_arrays(obj: Any, max_depth: int = 5) -> list[tuple[str, list[dict[str, Any]]]]:
    """Dotted paths of non-empty lists of dicts ("" for a top-level list)."""
    out: list[tuple[str, list[dict[str, Any]]]] = []

    def walk(node: Any, path: str, depth: int) -> None:
        if isinstance(node, list):
            if node and all(isinstance(x, dict) for x in node):
                out.append((path, node))
        elif isinstance(node, dict) and depth < max_depth:
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else str(k), depth + 1)

    walk(obj, "", 0)
    return out


def plain_key(name: str) -> str:
    """A key as compared: `applyUrl`, `apply_url` and `ApplyURL` are one."""
    return name.lower().replace("_", "").replace("-", "")


def _best_array(
    obj: Any, task: ScrapeTask
) -> tuple[str, list[dict[str, Any]], list[str], int] | None:
    """The array likeliest to hold the records: one with a title key, scored by the task's keys."""
    titles = {plain_key(k) for k in task.title_keys}
    known = titles | {plain_key(k) for k in task.url_keys}
    for field in task.fields:
        known |= {plain_key(k) for k in (field.name, *field.keys)}
    best: tuple[str, list[dict[str, Any]], list[str], int] | None = None
    for path, items in find_arrays(obj):
        seen: dict[str, None] = {}
        for item in items[:5]:
            seen.update(dict.fromkeys(item))
        keys = list(seen)
        if not any(plain_key(k) in titles for k in keys):
            continue
        score = min(len(items), 100) * (1 + sum(1 for k in keys if plain_key(k) in known))
        if best is None or score > best[3]:
            best = (path, items, keys, score)
    return best


def rank_candidates(entries: list[NetEntry], task: ScrapeTask) -> list[Candidate]:
    """One candidate per response (its likeliest array), highest score first."""
    out = []
    for e in entries:
        best = _best_array(e.json, task)
        if best:
            path, items, keys, score = best
            out.append(Candidate(e.index, e.url, e.method, path, len(items), keys, score))
    return sorted(out, key=lambda c: -c.score)


def _shorten(obj: Any, n: int = 150) -> Any:
    if isinstance(obj, str):
        return obj if len(obj) <= n else obj[:n] + "…"
    if isinstance(obj, dict):
        return {k: _shorten(v, n) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_shorten(v, n) for v in obj]
    return obj


def _scalars_outside(obj: Any, skip_path: str, max_depth: int = 3) -> dict[str, Any]:
    out: dict[str, Any] = {}

    def walk(node: Any, path: str, depth: int) -> None:
        if not isinstance(node, dict) or depth > max_depth:
            return
        for k, v in node.items():
            p = f"{path}.{k}" if path else str(k)
            if p == skip_path:
                continue
            if isinstance(v, dict):
                walk(v, p, depth + 1)
            elif not isinstance(v, list) and str(k).lower() in PAGE_BODY_KEYS:
                out[p] = v

    walk(obj, "", 0)
    return out


def pagination_hints(url: str, body: Any, array_path: str) -> tuple[list[str], dict[str, Any]]:
    """(matching query params as k=v, scalar body keys outside the array)."""
    params = [
        f"{k}={v}"
        for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True)
        if k.lower() in PAGE_PARAMS
    ]
    return params, _scalars_outside(body, array_path)


class NetworkLog:
    """The XHR, fetch and document responses of a browser context, the newest `MAX_ENTRIES`."""

    def __init__(self, task: ScrapeTask, settings: AgentSettings) -> None:
        self.entries: list[NetEntry] = []
        self._task = task
        self._settings = settings
        self._next = 0
        self._reading: set[asyncio.Task[None]] = set()

    def attach(self, context: BrowserContext) -> None:
        context.on("response", self._on_response)

    def _on_response(self, response: Response) -> None:
        rtype = response.request.resource_type
        if rtype not in ("xhr", "fetch", "document"):
            return
        entry = NetEntry(
            self._next,
            response.url,
            response.request.method,
            response.status,
            rtype,
            response.headers.get("content-type", ""),
        )
        self._next += 1
        self.entries.append(entry)
        del self.entries[:-MAX_ENTRIES]
        reading = asyncio.get_running_loop().create_task(self._read(response, entry))
        self._reading.add(reading)
        reading.add_done_callback(self._reading.discard)

    async def _read(self, response: Response, entry: NetEntry) -> None:
        try:
            entry.post_data = (response.request.post_data or "")[:2000] or None
        except Exception:  # a binary body
            entry.post_data = None
        if entry.resource_type == "document" and "json" not in entry.content_type:
            return
        try:
            body = await response.body()
            entry.size = len(body)
            if len(body) < MAX_BODY_BYTES and (
                "json" in entry.content_type or body.lstrip()[:1] in (b"{", b"[")
            ):
                entry.json = json.loads(body)
                self._trim()
        except Exception:  # the body is gone (navigation) or is not JSON
            return

    def _trim(self) -> None:
        parsed = [e for e in self.entries if e.json is not None]
        kept = sum(e.size for e in parsed)
        for entry in parsed:
            if kept <= MAX_KEPT_BYTES:
                return
            entry.json = None
            kept -= entry.size

    async def settle(self) -> None:
        """Give the responses seen so far a while to have their bodies read."""
        if self._reading:
            await asyncio.wait(list(self._reading), timeout=SETTLE_S)

    def list_text(self, limit: int = 10) -> str:
        lines = [
            f"#{c.index} {c.method} {c.url[:120]} path={c.path} items={c.count} "
            f"keys={','.join(c.keys[:8])} score={c.score}"
            for c in rank_candidates(self.entries, self._task)[:limit]
        ] or [f"no JSON array of {self._task.plural} seen"]
        other = [e for e in self.entries if e.json is None][-5:]
        if other:
            lines.append("other requests:")
            lines += [
                f"#{e.index} {e.method} {e.status} {e.resource_type} {e.url[:100]}" for e in other
            ]
        return "\n".join(lines)[: self._settings.crawl_network_list_cap]

    def inspect_text(self, index: int) -> str:
        e = next((x for x in self.entries if x.index == index), None)
        if e is None:
            return f"error: no request #{index}"
        lines = [f"url: {e.url}", f"method: {e.method} status: {e.status}"]
        if e.post_data:
            lines.append(f"post body: {e.post_data[:500]}")
        best = _best_array(e.json, self._task)
        if best is None:
            lines.append(f"no array of {self._task.plural} found in this response")
        else:
            path, items, _, _ = best
            lines += [f"array path: {path or '(top level)'}", f"items: {len(items)}"]
            sample = json.dumps(_shorten(items[0]), ensure_ascii=False)
            lines.append(f"sample item: {sample[:1200]}")
        params, scalars = pagination_hints(e.url, e.json, best[0] if best else "")
        if params:
            lines.append("pagination query params: " + " ".join(params))
        if scalars:
            lines.append("body fields: " + " ".join(f"{k}={v}" for k, v in scalars.items()))
        return "\n".join(lines)[: self._settings.crawl_network_inspect_cap]
