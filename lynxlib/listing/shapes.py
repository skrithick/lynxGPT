"""Arrays of records in JSON: which key holds which field, and how a record is linked to."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

from lynxlib.documents import clean_text
from lynxlib.documents.dom import FULL_TEXT_CHARS
from lynxlib.documents.embedded import (
    Keys,
    is_link,
    is_scalar,
    is_title,
    leaves,
    norm_key,
    pick,
    value_at,
    walk,
)
from lynxlib.documents.parsers import address_text, place_text
from lynxlib.documents.text import slugify, squash
from lynxlib.fetch import absolute_url, canonical_url
from lynxlib.listing.links import ids_in, is_id
from lynxlib.listing.rules import ListingRules, Record

Link = tuple[str | Keys, ...]  # an address with key paths to fill in

SAMPLE = 60  # items of an array looked at to learn its keys
MIN_SIGNS = 3

_WRAPPERS = frozenset(["rendered", "name", "label", "value", "text", "descriptor", "displayname"])
_SLUG = "slug()"  # after a key path: its value as a slug

_USABLE: dict[str, Callable[[Any], bool]] = {
    "place": lambda v: place_text(v) is not None,
    "value": is_scalar,
    "text": lambda v: isinstance(v, str),
    "texts": lambda v: isinstance(v, str | list),
    "names": lambda v: isinstance(v, list),
}


def _names(path: Keys) -> set[str]:
    names = {norm_key(path[-1])}
    if len(path) > 1 and norm_key(path[-1]) in _WRAPPERS:  # {"title": {"rendered": "..."}}
        names.add(norm_key(path[-2]))
    return names


def find_column(
    rows: list[dict[Keys, Any]], names: Iterable[str], ok: Callable[[Any], bool]
) -> Keys | None:
    """The key path that has one of `names` and a usable value in most rows.

    A row is an item as `embedded.leaves` gives it.
    """
    paths: dict[str, list[Keys]] = {}
    for path in dict.fromkeys(p for row in rows for p in row):
        for name in _names(path):
            paths.setdefault(name, []).append(path)
    for name in names:
        for path in sorted(paths.get(name, ()), key=len):
            if sum(ok(row.get(path)) for row in rows) >= 0.6 * len(rows):
                return path
    return None


def html_of(
    parts: Iterable[tuple[str, Any]], main_text_key: re.Pattern[str]
) -> tuple[str | None, bool]:
    """Named texts as one piece of HTML without repeats, and whether it is a record's whole text."""
    out: list[str] = []
    seen, main = "", False
    for name, value in parts:
        text = value if isinstance(value, str) else None
        if isinstance(value, list):
            text = "".join(f"<li>{v}</li>" for v in value if isinstance(v, str))
        plain = squash(clean_text(text) or "")
        # "$3a" points at another row of Next.js data
        if len(plain) < 40 or plain[:200] in seen:
            continue
        seen += " " + plain
        words = re.sub(r"(?<=[a-z])(?=[A-Z])|[_-]+", " ", name)
        heading = "" if "description" in name.lower() else f"<h3>{words.capitalize()}</h3>"
        body = text if "<" in (text or "") else (text or "").replace("\n", "<br>")
        out.append(f"{heading}<div>{body}</div>")
        main = main or bool(main_text_key.search(name))
    return "".join(out) or None, main and len(seen) >= FULL_TEXT_CHARS


@dataclass(frozen=True)
class Shape:
    """Where one site's JSON keeps its records, and each record's fields."""

    path: Keys
    fields: dict[str, Keys]
    texts: tuple[Keys, ...]
    link: Link | None
    rules: ListingRules = field(repr=False)

    def items(self, data: Any) -> list[dict[str, Any]]:
        return [item for item in pick(data, self.path) if isinstance(item, dict)]

    def records(self, data: Any, base: str) -> list[Record]:
        """The records that have a title and an address; `base` completes relative ones."""
        return [r for item in self.items(data) if (r := self._record(item, base))]

    def _record(self, item: dict[str, Any], base: str) -> Record | None:
        rules = self.rules
        got = {name: value_at(item, path) for name, path in self.fields.items()}
        title = clean_text(got.get("title"))
        url = render(self.link, item) if self.link else None
        if url is None and is_link(got.get("url")):
            url = absolute_url(base, got["url"])
        if not title or not is_title(title) or rules.list_title.search(title) or not url:
            return None
        record: Record = {"title": title, "url": url}
        record[rules.id_field] = clean_text(got.get(rules.id_field)) or canonical_url(url)
        for name, wanted in rules.fields.items():
            if (value := _field(got.get(name), wanted.kind, item)) is not None:
                record[name] = value
        text, full = html_of(((p[-1], value_at(item, p)) for p in self.texts), rules.main_text_key)
        if text and full:
            record["description"] = text
        return record


def _field(value: Any, kind: str, item: dict[str, Any]) -> str | list[str] | None:
    if kind == "place":
        where = place_text(value)
        whole = address_text(item) if where else None  # "city" and "country" side by side
        return whole if where and whole and where in whole else where
    if kind == "names":
        found = [name for v in value if (name := place_text(v))] if isinstance(value, list) else []
        return found or None
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value if is_scalar(v))
    text = clean_text(value)
    return None if not text or text.startswith("$") else text


def render(link: Link, item: Any) -> str | None:
    """An item's address by a learned link, or None when the item lacks a part of it."""
    out = []
    for part in link:
        if isinstance(part, str):
            out.append(part)
            continue
        value = value_at(item, part[:-1] if part[-1] == _SLUG else part)
        if not is_scalar(value):
            return None
        out.append(slugify(str(value)) if part[-1] == _SLUG else str(value))
    return "".join(out)


def learn_link(items: list[dict[str, Any]], title: Keys, hrefs: Iterable[str]) -> Link | None:
    """How the page builds a record's address from its data, proved on the links it shows."""
    shown = {unquote(h) for h in hrefs}
    rows = [leaves(item) for item in items[:SAMPLE]]
    varied: list[Keys] = []  # tell one record from another
    other: list[Keys] = []
    for path in dict.fromkeys(p for row in rows for p in row):
        values = [str(row[path]) for row in rows if is_scalar(row.get(path))]
        if len(values) >= 0.6 * len(rows) and len(set(values)) >= 0.8 * len(values):
            varied.append(path)
        elif len(set(values)) > 1:
            other.append(path)
    by_token: dict[str, str] = {}
    for href in shown:
        for token in re.split(r"[/?&=#]", href):
            by_token.setdefault(token, href)
            for number in ids_in(token):
                by_token.setdefault(number, href)
    best: tuple[int, Link] | None = None
    tried = 0
    apart = max(1, len(rows) // 8)
    for item, row in list(zip(items, rows, strict=False))[::apart]:
        keys = {str(row[p]): p for p in reversed(varied) if is_scalar(row.get(p))}
        keys.setdefault(slugify(str(value_at(item, title))), (*title, _SLUG))
        keys = {v: p for v, p in keys.items() if len(v) >= 3 and "/" not in v}
        match = next((by_token[v] for v in keys if v in by_token), None)
        if match is None:
            continue
        keys = {str(row[p]): p for p in other if len(str(row.get(p) or "")) >= 3} | keys
        parts: list[str | Keys] = [match]
        for value in sorted(keys, key=len, reverse=True):
            parts = [piece for p in parts for piece in _split(p, value, keys[value])]
        link = tuple(p for p in parts if p != "")
        hits = sum(render(link, each) in shown for each in items[:SAMPLE])
        if best is None or hits > best[0]:
            best = hits, link
        tried += 1
        if tried == 8:
            break
    if best is None or best[0] < min(3, len(items)) or all(isinstance(p, str) for p in best[1]):
        return None
    return best[1]


def _split(part: str | Keys, value: str, path: Keys) -> list[str | Keys]:
    if not isinstance(part, str):
        return [part]
    at = re.search(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", part)
    return [part[: at.start()], path, part[at.end() :]] if at else [part]


def _signs(
    rows: list[dict[Keys, Any]], fields: dict[str, Keys], where: str, rules: ListingRules
) -> int:
    """How many things say that these are records, and not people, offices, events or articles."""
    names = {norm_key(key) for row in rows[:5] for path in row for key in path}
    urls = [str(row.get(fields["url"])) for row in rows] if "url" in fields else []
    linked = sum(bool(rules.record_word.search(urlsplit(u).path)) for u in urls if is_link(u))
    signs = [
        norm_key(fields["title"][-1]) in rules.sure_title_keys,
        *(not group.isdisjoint(fields) for group in rules.evidence_fields),
        *(any(pattern.search(n) for n in names) for pattern in rules.evidence_keys),
        bool(rules.record_key.search(where)),
        2 * linked > len(rows),
    ]
    return sum(signs)


def record_arrays(
    data: Any, where: str, rules: ListingRules, hrefs: Iterable[str] = ()
) -> list[Shape]:
    """The arrays in `data` that list records which can be linked to.

    `where` is the path of the request that brought `data`, and `hrefs` are the page's links.
    """
    groups: dict[Keys, list[dict[str, Any]]] = {}
    for path, node in walk(data):
        if isinstance(node, dict) and path and path[-1] == "*":
            groups.setdefault(path, []).append(node)
    shapes = []
    for path, items in groups.items():
        name = ".".join(p for p in path if p != "*")
        if rules.side_array.search(name) or rules.facet_array.search(name.rpartition(".")[2]):
            continue
        rows = [leaves(item, rules.place_keys) for item in items[:SAMPLE]]
        title = find_column(rows, rules.title_keys, is_title)
        if title is None:
            continue
        fields = _fields(rows, title, rules)
        if rules.place_field in fields:
            titles = [clean_text(row.get(title)) for row in rows]
            places = [place_text(row.get(fields[rules.place_field])) for row in rows]
            if 2 * sum(t == p for t, p in zip(titles, places, strict=True)) >= len(rows):
                continue  # a list of offices
        if _signs(rows, fields, f"{where} {name}", rules) < MIN_SIGNS:
            continue
        texts = dict.fromkeys(
            p for row in rows for p, v in row.items() if v and rules.text_key.search(p[-1])
        )
        link = learn_link(items, title, hrefs)
        if link is None and "url" not in fields:
            continue
        # The id in a record's address is the one that lasts; a CMS gives each item another.
        shown_id = [p for p in link or () if isinstance(p, tuple) and p[-1] != _SLUG]
        if len(shown_id) == 1 and all(is_id(str(r.get(shown_id[0]))) for r in rows):
            fields[rules.id_field] = shown_id[0]
        shapes.append(Shape(path, fields, tuple(texts), link, rules))
    return shapes


def _fields(rows: list[dict[Keys, Any]], title: Keys, rules: ListingRules) -> dict[str, Keys]:
    fields = {"title": title}
    for key, names, ok in (
        ("url", rules.url_keys, is_link),
        (rules.id_field, rules.id_keys, is_scalar),
        *((name, f.names, _USABLE[f.kind]) for name, f in rules.fields.items()),
    ):
        if (found := find_column(rows, names, ok)) and found != title:
            fields[key] = found
    for key in ("url", rules.id_field):  # the same for every record: the site's, not the record's
        if key in fields:
            values = [str(row.get(fields[key])) for row in rows]
            if len(set(values)) < 0.8 * len(values):
                del fields[key]
    return fields
