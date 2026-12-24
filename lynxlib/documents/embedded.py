"""The JSON that a page carries in its scripts and attributes, and ways to look around in it.

Everything here reads untrusted data of any shape, so nothing raises on odd input.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections import deque
from collections.abc import Collection, Iterable, Iterator
from typing import Any

from lynxlib.documents.dom import Element
from lynxlib.documents.parsers import clean_text

Keys = tuple[str, ...]  # keys down to a value; "*" stands for every element of a list

MAX_NODES = 300_000  # values looked at in one document

_PARSED = re.compile(r"""JSON\.parse\(\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""")
_ASSIGNED = re.compile(r"""[\w$\])"']\s*=\s*(?=[\[{]["\[{])""")
_FLIGHT = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_FLIGHT_ROW = re.compile(r"(?:^|\n)[0-9a-f]+:(?=[\[{])")


def loads(text: str) -> Any:
    """The JSON value, or None."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _js_string(literal: str) -> str:
    """The value of a JavaScript string literal, near enough for the JSON inside it."""
    if literal.startswith("'"):
        literal = '"' + literal[1:-1].replace("\\'", "'").replace('"', '\\"') + '"'
        literal = literal.replace('\\\\"', '\\"')
    value = loads(re.sub(r"\\x([0-9a-fA-F]{2})", r"\\u00\1", literal))
    return value if isinstance(value, str) else ""


def _decode_each(text: str, starts: Iterable[int]) -> Iterator[Any]:
    decoder, done = json.JSONDecoder(), 0
    for at in starts:
        if at < done:  # inside a value that was already read
            continue
        with contextlib.suppress(ValueError, RecursionError):
            value, done = decoder.raw_decode(text, at)
            yield value


def embedded_json(doc: Element, html: str) -> list[Any]:
    """Every JSON object and array in a page's scripts and attributes, schema.org data aside.

    `doc` is `dom.parse_dom(html)`.
    """
    found: list[Any] = []
    for script in doc.iter("script"):
        text, kind = script.text or "", script.get("type") or ""
        if "ld+json" in kind or len(text) < 50:
            continue
        if "json" in kind:
            found.append(loads(text))
            continue
        if "__next_f" in text:
            continue
        found += [loads(_js_string(m[1])) for m in _PARSED.finditer(text)]
        found += _decode_each(text, [m.end() for m in _ASSIGNED.finditer(text)][:200])
    flight = "".join(_js_string(m[1]) for m in _FLIGHT.finditer(html))
    found += _decode_each(flight, [m.end() for m in _FLIGHT_ROW.finditer(flight)])
    for value in doc.xpath("//@*[string-length() > 200]"):
        if value.lstrip()[:1] in ("{", "["):
            found.append(loads(value))
    return [data for data in found if isinstance(data, dict | list)]


def schema_nodes(doc: Element, schema_type: str) -> Iterator[dict[str, Any]]:
    """Every schema.org object of one type ("Event") in a page's JSON-LD."""
    for script in doc.iter("script"):
        if "ld+json" not in (script.get("type") or ""):
            continue
        # Raw line breaks inside strings are common, and strict JSON refuses them.
        try:
            data = json.loads(script.text or "", strict=False)
        except (ValueError, RecursionError):
            continue
        for _, node in walk(data):
            kind = node.get("@type") if isinstance(node, dict) else None
            if kind == schema_type or (isinstance(kind, list) and schema_type in kind):
                yield node


def walk(data: Any, max_depth: int = 16) -> Iterator[tuple[Keys, Any]]:
    """Every value with its path, breadth first."""
    queue: deque[tuple[Keys, Any]] = deque([((), data)])
    left = MAX_NODES
    while queue and left > 0:
        path, node = queue.popleft()
        left -= 1
        yield path, node
        if len(path) >= max_depth:
            continue
        if isinstance(node, dict):
            queue.extend(((*path, str(k)), v) for k, v in node.items())
        elif isinstance(node, list):
            queue.extend(((*path, "*"), v) for v in node)


def pick(data: Any, path: Keys) -> list[Any]:
    """The values at a path, lists on the way flattened."""
    nodes = [data]
    for step in path:
        if step == "*":
            nodes = [x for node in nodes if isinstance(node, list) for x in node]
        else:
            nodes = [node[step] for node in nodes if isinstance(node, dict) and step in node]
    return nodes


def value_at(item: Any, path: Keys) -> Any:
    """The one value at a path without lists, or None."""
    for step in path:
        item = item.get(step) if isinstance(item, dict) else None
    return item


def norm_key(key: str) -> str:
    """A key for comparing, so that "Start_Date" and "startDate" are one."""
    return re.sub(r"[^a-z0-9]", "", key.lower())


def leaves(item: Any, whole: Collection[str] = ()) -> dict[Keys, Any]:
    """An item's values by path, objects opened three deep.

    An object under a key in `whole` (as `norm_key` gives it) is also kept as it is.
    """
    out: dict[Keys, Any] = {}
    todo: list[tuple[Keys, Any]] = [((), item)]
    while todo:
        path, node = todo.pop(0)
        if isinstance(node, dict):
            if path and whole and norm_key(path[-1]) in whole:
                out[path] = node
            if len(path) < 3:
                todo += [((*path, str(k)), v) for k, v in node.items()]
        else:
            out[path] = node
    return out


def is_link(value: Any) -> bool:
    """True for a string that is a web address or a path on the site."""
    return (
        isinstance(value, str)
        and value.startswith(("http://", "https://", "/"))
        and " " not in value
    )


def is_scalar(value: Any) -> bool:
    """True for a number or a string that says something."""
    return isinstance(value, str | int) and not isinstance(value, bool) and str(value).strip() != ""


def is_title(value: Any) -> bool:
    """True for a string that can be the title of something: 2 to 200 characters, with a word."""
    text = clean_text(value) if isinstance(value, str) else None
    return bool(
        text
        and 2 <= len(text) <= 200
        and re.search(r"[^\W\d_]{2}", text)
        and not text.startswith(("http", "/", "$"))
    )
