"""How a listing turns its pages: in the request behind it, or in its address."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from lynxlib.documents.embedded import Keys, is_link, leaves, loads, norm_key
from lynxlib.documents.text import squash
from lynxlib.fetch import absolute_url, canonical_url, registrable_domain
from lynxlib.listing.page import Page
from lynxlib.listing.source import Reply

BIG_PAGE = 100  # records asked for at once, where the request says how many it wants

_PAGE_KEYS = (
    "page", "p", "pg", "pageno", "pagenum", "pagenumber", "currentpage", "pageindex", "paged",
    "fwppaged",
)  # fmt: skip
_OFFSET_KEYS = ("offset", "start", "from", "skip", "startindex", "startrow", "first", "begin")
_SIZE_KEYS = (
    "limit", "size", "num", "perpage", "pagesize", "rows", "resultlimit", "resultsperpage",
    "count", "take", "maxresultsize", "hitsperpage", "max",
)  # fmt: skip


@dataclass(frozen=True)
class Pager:
    """The one value in a request that turns its pages."""

    spot: str  # "query", "json" or "form"
    path: Keys
    start: int
    step: int

    def turn(self, request: Reply, n: int) -> Reply:
        """The request for the n-th page after the first."""
        return put(request, self.spot, self.path, self.start + n * self.step)


def _pairs(request: Reply) -> list[tuple[str, dict[Keys, Any]]]:
    query: dict[Keys, Any] = {
        (k,): v for k, v in parse_qsl(urlsplit(request.url).query, keep_blank_values=True)
    }
    spots: list[tuple[str, dict[Keys, Any]]] = [("query", query)]
    if request.body:
        data = loads(request.body)
        if isinstance(data, dict):
            spots.append(("json", leaves(data)))
        elif "=" in request.body:
            spots.append(("form", {(k,): v for k, v in parse_qsl(request.body, True)}))
    return spots


def put(request: Reply, spot: str, path: Keys, value: int) -> Reply:
    """The same request with one value changed; its method and the rest of its body stay."""
    if spot == "json":
        body = json.loads(request.body or "{}")
        node = body
        for step in path[:-1]:
            node = node[step]
        node[path[-1]] = str(value) if isinstance(node.get(path[-1]), str) else value
        return replace(request, body=json.dumps(body), data=None)
    if spot == "form":
        pairs = [(k, v) for k, v in parse_qsl(request.body or "", True) if k != path[0]]
        return replace(request, body=urlencode([*pairs, (path[0], str(value))]), data=None)
    return replace(request, url=with_param(request.url, path[0], value), data=None)


def with_param(url: str, name: str, value: int) -> str:
    """The address with one query parameter set."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(k == name for k, _ in query):
        query = [(k, str(value) if k == name else v) for k, v in query]
    else:
        query.append((name, str(value)))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return int(value) if isinstance(value, str) and value.isdecimal() and len(value) < 9 else None


def _spot(request: Reply, names: tuple[str, ...]) -> tuple[str, Keys, int] | None:
    for spot, values in _pairs(request):
        named = {norm_key(p[-1]): p for p in reversed(values)}
        for name in names:
            if name in named and (n := _number(values[named[name]])) is not None:
                return spot, named[name], n
    return None


def bigger(request: Reply, rows: int) -> Reply | None:
    """The first page again with more records on it, if the request says how many it wants."""
    size = _spot(request, _SIZE_KEYS)
    if size is None or not 0 < size[2] < BIG_PAGE or rows < size[2]:
        return None
    return put(request, size[0], size[1], BIG_PAGE)


def named_pager(request: Reply) -> bool:
    """Whether the request itself says which page it wants."""
    return bool(_spot(request, _PAGE_KEYS) or _spot(request, _OFFSET_KEYS))


def pagers(request: Reply, rows: int) -> list[Pager]:
    """Ways to ask for the next page: what the request already names, else the usual names."""
    known = []
    if page := _spot(request, _PAGE_KEYS):
        known.append(Pager(*page, step=1))
    if offset := _spot(request, _OFFSET_KEYS):
        known.append(Pager(*offset, step=rows))
    if known or request.method != "GET":
        return known
    return [Pager("query", ("page",), 1, 1), Pager("query", ("offset",), 0, rows)]


def next_link(page: Page) -> str | None:
    """The address of the next page of a listing."""
    for link in page.doc.iter("link"):
        if "next" in (link.get("rel") or "").split():
            return absolute_url(page.url, link.get("href"))
    here = canonical_url(page.url)
    for a, url in page.links:
        words = " ".join(a.get(k) or "" for k in ("rel", "aria-label", "title", "class"))
        text = squash(a.text_content())
        named = re.search(r"\bnext\b", words, re.I) or re.fullmatch(
            r"next(?: page)?\s*[›»>→]*|[›»>→]", text, re.I
        )
        if (
            named
            and registrable_domain(url) == registrable_domain(page.url)
            and canonical_url(url) != here
        ):
            return url
    numbered = [url for a, url in page.links if squash(a.text_content()) == "2"]
    return next((u for u in numbered if page_rule(page.url, u) is not None), None)


def page_rule(first: str, second: str) -> Callable[[int], str] | None:
    """From the addresses of two pages in a row, the address of the n-th page after the first."""
    a, b = urlsplit(first), urlsplit(second)
    if a.netloc == b.netloc and a.path.rstrip("/") == b.path.rstrip("/"):
        before = dict(parse_qsl(a.query))
        for name, raw in parse_qsl(b.query):
            value, old = _number(raw), _number(before.get(name))
            if value is None or value == old:
                continue
            is_page = norm_key(name) in _PAGE_KEYS or value == 2
            start = old if old is not None else (1 if is_page and value == 2 else 0)
            step = value - start
            if step > 0:
                # A next link that lost the search ("?p=2" from "?k=India") would list the world.
                whole = second if before.keys() <= dict(parse_qsl(b.query)).keys() else first
                return lambda n: with_param(whole, name, start + n * step)
    # "/search&p=2", for a script to put right
    if m := re.search(r"&(\w+)=2$", b.path):
        param = m[1]
        return lambda n: with_param(first, param, n + 1)
    if m := re.search(r"/page[/-](?=2(?:/|$))", b.path):
        head, tail = b.path[: m.end()], b.path[m.end() + 1 :]
        return lambda n: urlunsplit(b._replace(path=f"{head}{n + 1}{tail}"))
    return None


def reply_next(data: Any, base: str) -> str | None:
    """The address of the next page that a JSON reply gives itself."""
    if not isinstance(data, dict):
        return None
    for path, value in leaves(data).items():
        name = norm_key(path[-1])
        if name in ("next", "nextpage", "nextpageurl", "nexturl", "nextlink") and is_link(value):
            return absolute_url(base, value)
    return None
