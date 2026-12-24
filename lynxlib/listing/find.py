"""The listing on one page: the fullest of what its JSON, its links and its schema.org data show."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from lynxlib.documents.dom import naming_attributes, visible_text
from lynxlib.documents.embedded import Keys, leaves, norm_key, schema_nodes
from lynxlib.documents.text import squash
from lynxlib.fetch import canonical_url
from lynxlib.listing.links import record_links
from lynxlib.listing.page import Page
from lynxlib.listing.paging import next_link
from lynxlib.listing.rules import ListingRules, Record
from lynxlib.listing.shapes import Shape, record_arrays
from lynxlib.listing.source import Reply

# What a source counts for against links, record for record.
_SCHEMA_WEIGHT = 1.4
_JSON_WEIGHT = 1.3
_UNSEEN_WEIGHT = 0.2


def _same(url: str) -> str:
    """The address without tracking, but with the "#/item/12" that some sites route by."""
    fragment = url.partition("#")[2]
    return canonical_url(url) + (f"#{fragment}" if fragment.startswith(("/", "!")) else "")


@dataclass
class Found:
    """A listing as one page or reply shows it."""

    records: list[Record]
    id_field: str
    source: Reply | None = None  # the reply that holds it; None when it is in the page itself
    shape: Shape | None = None
    rows: int = 0  # items in the reply, usable or not
    total: int | None = None  # how many records the site says there are
    complete: bool = True
    shown: bool = True  # False for a reply whose records are nowhere in the page's words

    def add(self, records: Iterable[Record]) -> int:
        """Adds the records not seen before, and says how many there were."""
        # By address too: the same record may come from JSON with an id and from a link without.
        key = self.id_field
        seen = {k for r in self.records for k in (r[key], _same(r["url"]))}
        fresh = {r[key]: r for r in records if seen.isdisjoint((r[key], _same(r["url"])))}
        self.records += fresh.values()
        return len(fresh)

    def judge(self) -> None:
        """A listing that says it has clearly more records than were read is not complete."""
        if self.total and len(self.records) < 0.95 * self.total:
            self.complete = False


def json_total(data: Any, path: Keys, rows: int, names: Iterable[str]) -> int | None:
    """The count that a reply states next to its array, under one of `names`."""
    levels = [data]
    for step in path:
        node = levels[-1]
        if step == "*" or not isinstance(node, dict) or step not in node:
            break
        levels.append(node[step])
    for level in reversed(levels):
        values = {norm_key(p[-1]): v for p, v in leaves(level).items() if p and len(p) <= 2}
        for name in names:
            value = values.get(name)
            if isinstance(value, str) and value.isdecimal():
                value = int(value[:9])
            if isinstance(value, int) and not isinstance(value, bool) and value >= rows:
                return value
    return None


def shown_total(page: Page, shown: int, rules: ListingRules) -> int | None:
    """How many records the page says there are: the count nearest to what it shows, from above."""
    text = visible_text(page.doc)[:100_000]
    found = [next(filter(None, m.groups())) for m in rules.shown_total.finditer(text)]
    # With a pager on the page, "10 results" is the size of this page.
    least = shown + 1 if has_more(page, rules) or next_link(page) else shown
    return min((n for f in found if (n := int(f.replace(",", ""))) >= least), default=None)


def has_more(page: Page, rules: ListingRules) -> bool:
    """The page has a button or pager that shows further records."""
    for el in page.doc.iter("button", "a", "input"):
        text = squash(el.text_content() or el.get("value") or "") or el.get("aria-label") or ""
        if (
            len(text) < 40
            and rules.more_button.fullmatch(text.strip())
            and el.get("disabled") is None
        ):
            return True
    return any(
        re.search(r"\bpag(?:er|ination)\b", naming_attributes(el), re.I)
        and len(visible_text(el)) > 2
        for el in page.doc.iter("ul", "div", "nav")
    )


def dedupe(records: Iterable[Record], id_field: str) -> list[Record]:
    """One record per id, the first of each."""
    return list({r[id_field]: r for r in reversed(list(records))}.values())[::-1]


def best_listing(page: Page, replies: Iterable[Reply], rules: ListingRules) -> Found | None:
    """The fullest listing the page shows, or None. JSON wins a near tie: it says more per record.

    `replies` are the JSON the page asked for.
    """
    hrefs = [url for _, url in page.links]
    options: list[tuple[float, Found]] = []
    words = squash(page.html).casefold()

    def consider(found: Found, weight: float) -> None:
        found.records = dedupe(found.records, rules.id_field)
        if found.records:
            options.append((weight * len(found.records), found))

    if rules.schema_type and rules.schema_record:
        nodes = schema_nodes(page.doc, rules.schema_type)
        posts = [r for node in nodes if "url" in (r := rules.schema_record(node, page.url))]
        if len(posts) >= 2:
            for post in posts:
                post.setdefault(rules.id_field, canonical_url(post["url"]))
            consider(Found(posts, rules.id_field), _SCHEMA_WEIGHT)
    for source in [*replies, *(Reply(page.url, "", None, blob) for blob in page.blobs)]:
        asked = bool(source.method)  # else it is in the page itself
        where = urlsplit(source.url).path if asked else ""
        for shape in record_arrays(source.data, where, rules, hrefs):
            items = shape.items(source.data)
            records = shape.records(source.data, page.url)
            # A reply that the page asked for but does not show is seldom its listing.
            seen = any(r["title"].casefold() in words for r in records[:50])
            found = Found(records, rules.id_field, source if asked else None, shape, len(items))
            found.total = json_total(source.data, shape.path, len(items), rules.total_keys)
            found.shown = seen or not asked
            consider(found, _JSON_WEIGHT if found.shown else _UNSEEN_WEIGHT)
    consider(Found(record_links(page, rules), rules.id_field), 1.0)
    if not options:
        return None
    best = max(options, key=lambda o: o[0])[1]
    for _, other in options:  # some pages ask one API per region
        if (
            other is not best
            and best.source is not None
            and other.source is not None
            and best.shape is not None
            and other.shape is not None
            and other.shown
            and (other.shape.path, other.shape.fields["title"])
            == (best.shape.path, best.shape.fields["title"])
        ):
            best.add(other.records)
    if best.total is None:
        best.total = shown_total(page, len(best.records), rules)
    return best
