"""Findings read off pages and captured requests, so that the model only has to confirm them."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from lynxlib.agent.network import NetEntry, find_arrays, plain_key, rank_candidates
from lynxlib.agent.task import ScrapeTask

PAGE_NAMES = ("page", "p", "pg", "pageno", "pagenum", "pagenumber", "page_number", "currentpage")
OFFSET_NAMES = ("offset", "start", "from", "skip", "startindex", "start_index", "first")
SIZE_NAMES = (
    "limit", "size", "num", "count", "per_page", "perpage", "pagesize", "page_size", "rows",
    "result_limit", "results_per_page", "max",
)  # fmt: skip


def _pick(
    item: dict[str, Any], names: tuple[str, ...], *, url: bool = False, many: bool = False
) -> str | None:
    """The first key of `names` holding a non-empty text (or with `many`, a list of texts)."""
    keys = {plain_key(k): k for k in item}
    for name in names:
        key = keys.get(plain_key(name))
        value = item.get(key) if key else None
        if many and isinstance(value, list) and value and all(isinstance(v, str) for v in value):
            return key
        if isinstance(value, str) and value.strip():
            if url and not value.startswith(("http://", "https://", "/")):
                continue
            return key
    return None


def _int(v: Any) -> int | None:
    return int(v) if isinstance(v, int) or (isinstance(v, str) and v.isdigit()) else None


def pagination_from_link(link: dict[str, Any] | None, page_url: str) -> dict[str, Any]:
    """Pagination findings from the page's next-page link, or a page=1 in its own URL.

    `link` holds the link's `href`, `selector` and query `params` (as "name=value").
    """
    current = dict(parse_qsl(urlsplit(page_url).query))
    for kv in (link or {}).get("params", []):
        name, _, raw = kv.partition("=")
        value = _int(raw)
        if value is None:
            continue
        if name.lower() in PAGE_NAMES or (value == 2 and current.get(name, "1") == "1"):
            return {
                "pagination_kind": "page_param",
                "pagination_param": name,
                "pagination_start": 1,
            }
        start = _int(current.get(name)) or 0
        if value > start:
            return {
                "pagination_kind": "offset_param",
                "pagination_param": name,
                "pagination_start": start,
                "page_size": value - start,
            }
    if link and link.get("selector") and link.get("href") != page_url:
        return {"pagination_kind": "next_link", "next_selector": link["selector"]}
    for name, raw in current.items():
        if name.lower() in PAGE_NAMES and raw == "1":
            return {
                "pagination_kind": "page_param",
                "pagination_param": name,
                "pagination_start": 1,
            }
    return {}


def _paging(url: str, body: dict[str, Any] | None, n_items: int) -> dict[str, Any]:
    for in_body, source in ((False, dict(parse_qsl(urlsplit(url).query))), (True, body or {})):
        lower = {k.lower(): k for k in source}
        size = next((_int(source[lower[n]]) for n in SIZE_NAMES if n in lower), None)
        for kind, names, default in (
            ("page_param", PAGE_NAMES, 1),
            ("offset_param", OFFSET_NAMES, 0),
        ):
            name = next((lower[n] for n in names if n in lower), None)
            if name is None:
                continue
            start = _int(source[name])
            return {
                "pagination_kind": kind,
                "pagination_param": name,
                "pagination_start": default if start is None else start,
                "pagination_in_body": in_body,
                "page_size": size or (n_items if kind == "offset_param" else None),
            }
    return {"pagination_kind": "none"}


def _items(entry: NetEntry, task: ScrapeTask) -> tuple[str, list[dict[str, Any]]] | None:
    """The response's largest array of objects that have a title key."""
    arrays = [
        (path, items) for path, items in find_arrays(entry.json) if _pick(items[0], task.title_keys)
    ]
    return max(arrays, key=lambda a: len(a[1])) if arrays else None


def api_from_entry(entry: NetEntry, task: ScrapeTask) -> dict[str, Any] | None:
    """record_findings arguments for a captured response, or None if it lists no records."""
    found = _items(entry, task)
    if found is None:
        return None
    path, items = found
    first = items[0]
    out: dict[str, Any] = {
        "strategy": "api",
        "api_endpoint": entry.url,
        "api_method": "POST" if entry.method == "POST" else "GET",
        "api_items_path": path,
        "api_title_key": _pick(first, task.title_keys),
        "api_url_key": _pick(first, task.url_keys, url=True),
        **{f"api_{f.name}_key": _pick(first, (*f.keys, f.name), many=f.many) for f in task.fields},
    }
    body: dict[str, Any] | None = None
    if entry.method == "POST" and entry.post_data:
        try:
            parsed = json.loads(entry.post_data)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            body = parsed
            out["api_post_body_json"] = entry.post_data
    out.update(_paging(entry.url, body, len(items)))
    return {k: v for k, v in out.items() if v is not None}


def best_api_entry(
    entries: list[NetEntry], task: ScrapeTask, endpoint: str | None = None
) -> NetEntry | None:
    """The captured response for `endpoint` if one was seen, else the likeliest one."""
    if endpoint:
        want = endpoint.split("?")[0]
        for e in reversed(entries):
            if e.json is not None and e.url.split("?")[0] == want:
                return e
    by_index = {e.index: e for e in entries}
    for candidate in rank_candidates(entries, task):
        entry = by_index[candidate.index]
        if _items(entry, task) is not None:
            return entry
    return None


def titles_of(entry: NetEntry, task: ScrapeTask) -> set[str]:
    """The titles a response lists, spaces and case evened out, to compare with a page's."""
    found = _items(entry, task)
    key = _pick(found[1][0], task.title_keys) if found else None
    if found is None or key is None:
        return set()
    return {" ".join(str(i.get(key, "")).split()).lower() for i in found[1]}
