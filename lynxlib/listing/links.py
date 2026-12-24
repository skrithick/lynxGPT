"""Records shown as repeated links or cards, and links that lead to a listing."""

from __future__ import annotations

import re
from collections import Counter
from urllib.parse import parse_qsl, unquote, urlsplit

from lynxlib.documents import parse_country
from lynxlib.documents.dom import (
    Element,
    in_chrome,
    naming_attributes,
    visible_strings,
    visible_text,
)
from lynxlib.documents.embedded import is_title
from lynxlib.documents.text import squash
from lynxlib.fetch import absolute_url, canonical_url, registrable_domain
from lynxlib.listing.page import Page
from lynxlib.listing.rules import ListingRules, Record

_ID = re.compile(r"\d{3,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f-]{20,}|(?=[a-z]*\d)[0-9a-z]{16,}", re.I)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")
_PLACE_HINT = re.compile(r"locat|\bcity|place|office|region|address|country", re.I)
_QUOTED_PATH = re.compile(r'["\\](/[\w/-]{1,80})[\\"]')
_STOP = frozenset(["body", "main", "ul", "ol", "table", "tbody", "section", "html"])
_HEADS = ("h1", "h2", "h3", "h4", "h5", "h6")


def is_id(token: str) -> bool:
    """True when a part of an address holds a number or code that a year alone is not."""
    return bool(_ID.search(_YEAR.sub("", token) if len(token) < 12 else token))


def ids_in(url: str) -> list[str]:
    """The numbers and codes in an address that may be a record's id."""
    return _ID.findall(url)


def link_group(url: str, rules: ListingRules) -> tuple[str, bool] | None:
    """The form of an address with its own part left out, and whether that part has an id."""
    parts = urlsplit(url)
    for name, value in parse_qsl(parts.query):
        if rules.id_param.search(name) and is_id(value):
            return f"{parts.netloc}{parts.path}?{name}", True
    tail = parts.path + ("#" + parts.fragment if parts.fragment.startswith(("/", "!/")) else "")
    segments = [s for s in tail.split("/") if s]
    if not segments:
        return None
    at = next((i for i, s in enumerate(segments) if is_id(unquote(s))), None)
    if at is not None:
        # the slug may come before the id or after it
        if at and "-" in segments[at - 1] and not rules.record_word.search(segments[at - 1]):
            segments[at - 1] = "*"
        form = [*segments[:at], "#", *("*" for _ in segments[at + 1 :])]
        return parts.netloc + "/" + "/".join(form), True
    return parts.netloc + "/" + "/".join([*segments[:-1], "*"]), False


def is_record_address(url: str, rules: ListingRules) -> bool:
    """Whether the address alone says it is one record's page."""
    group = link_group(url, rules)
    if group is None or rules.other_path.search(group[0].partition("/")[2]):
        return False
    return group[1] and bool(rules.record_word.search(group[0].partition("/")[2]))


def _cards(links: list[tuple[Element, str]]) -> dict[str, tuple[Element, list[Element]]]:
    """For each address, the largest element that holds no other of them, and its links."""
    above: dict[Element, set[str]] = {}
    anchors: dict[str, list[Element]] = {}
    for a, url in links:
        anchors.setdefault(url, []).append(a)
        for up in a.iterancestors():
            above.setdefault(up, set()).add(url)
    out = {}
    for url, found in anchors.items():
        node = found[0]
        while (up := node.getparent()) is not None and up.tag not in _STOP and len(above[up]) == 1:
            node = up
        out[url] = node, found
    return out


def _card_title(card: Element, anchors: list[Element], rules: ListingRules) -> str | None:
    def usable(text: str | None) -> str | None:
        text = squash(text or "")
        if (
            not is_title(text)
            or rules.generic_title.fullmatch(text)
            or rules.list_title.search(text)
        ):
            return None
        return text

    for a in anchors:  # a link around a whole card names the record in its heading
        for head in a.iter(*_HEADS):
            if text := usable(visible_text(head)):
                return text
    for a in anchors:
        strings = [text for text, _ in visible_strings(a)]
        inner = " ".join(strings)
        if len(inner) > 120 or (len(strings) > 2 and any(parse_country(s) for s in strings)):
            inner = strings[0]
        if text := usable(inner):
            return text
    for head in card.iter(*_HEADS):
        if text := usable(visible_text(head)):
            return text
    for a in anchors:
        if text := usable(a.get("title") or a.get("aria-label")):
            return text
    named = [
        t for t, el in visible_strings(card) if rules.title_class.search(naming_attributes(el))
    ]
    return next((text for t in named if (text := usable(t))), None)


def _card_facts(card: Element, title: str, rules: ListingRules) -> Record:
    """The place and other facts shown beside a record's title."""
    facts: Record = {}
    hinted: list[str] = []
    place = rules.place_field
    for text, el in visible_strings(card):
        if text == title or len(text) > 200:
            continue
        for fact in rules.card_facts:
            if (
                fact.name not in facts
                and len(text) <= fact.max_chars
                and (m := fact.pattern.search(text))
            ):
                facts[fact.name] = m[0]
                break
        else:
            if place is None or place in facts:
                continue
            bare = rules.place_label.sub("", text).strip(" ,|·•-–")
            if not bare or len(bare) >= 150 or bare in title:
                continue
            up = el.getparent()
            hint = naming_attributes(el) + " " + (naming_attributes(up) if up is not None else "")
            if parse_country(bare) is not None:
                facts[place] = bare
            elif _PLACE_HINT.search(hint):
                hinted.append(bare)
    if place and place not in facts and hinted:
        facts[place] = hinted[0]
    if rules.time_field:
        when = next((t.get("datetime") for t in card.iter("time") if t.get("datetime")), None)
        if when:
            facts[rules.time_field] = when
    return facts


def record_links(page: Page, rules: ListingRules) -> list[Record]:
    """Records shown as repeated links or cards. Menus, articles and category pages stay out."""
    groups: dict[tuple[str, bool], list[tuple[Element, str]]] = {}
    here, site = canonical_url(page.url), registrable_domain(page.url)
    for a, url in page.links:
        group = link_group(url, rules)
        if group is None or canonical_url(url) == here or in_chrome(a):
            continue
        if registrable_domain(url) != site and not rules.record_word.search(url):
            continue
        groups.setdefault(group, []).append((a, url))
    records: list[Record] = []
    for (form, has_id), links in groups.items():
        host, _, path = form.partition("/")
        sure = bool(rules.record_word.search(path))
        if rules.other_path.search(path) or not (
            sure or rules.section_word.search(f"{host}/{path}")
        ):
            continue
        found: list[Record] = []
        backed = 0
        for url, (card, anchors) in _cards(links).items():
            if title := _card_title(card, anchors, rules):
                facts = _card_facts(card, title, rules)
                backed += bool(facts)
                found.append(
                    {"title": title, "url": url, rules.id_field: canonical_url(url), **facts}
                )
        if not found or len({r["title"] for r in found}) < 0.2 * len(found):
            continue
        share = backed / len(found)
        if has_id:
            ok = sure or share >= 0.5 or (len(found) >= 3 and rules.section_word.search(path))
        else:
            ok = share >= (0.5 if sure else 0.7) and (sure or len(found) >= 3)
        if ok:
            records += found
    return records


def listing_links(page: Page, rules: ListingRules) -> list[str]:
    """Where a page's site keeps its listing, best first: "View all courses", "/courses"."""
    here, site = canonical_url(page.url), registrable_domain(page.url)
    scores: Counter[str] = Counter()
    for frame in page.doc.iter("iframe"):
        framed = absolute_url(page.url, frame.get("src"))
        # not the query: a chat widget's holds the address of the page around it
        if (
            framed
            and framed.startswith("http")
            and rules.section_word.search(framed.partition("?")[0])
        ):
            scores[framed] += 4
    for a, url in page.links:
        path = urlsplit(url).path
        if is_record_address(url, rules) or rules.other_path.search(path):
            continue
        if here.startswith(canonical_url(url)):  # the way back up
            continue
        text = squash(a.text_content())[:100] or a.get("aria-label") or a.get("title") or ""
        score = 3 * bool(rules.listing_link.search(text)) + 3 * bool(
            rules.listing_path.search(path)
        )
        if score and registrable_domain(url) != site and not rules.section_word.search(url):
            score = 0
        if score:
            scores[url] = max(scores[url], score)
    for path in dict.fromkeys(_QUOTED_PATH.findall(page.html)):  # a script builds the menu
        if rules.listing_path.search(path) and (quoted := absolute_url(page.url, path)):
            scores[quoted] = max(scores[quoted], 1)
    ranked: dict[str, str] = {}
    for url, _ in sorted(scores.items(), key=lambda s: (-s[1], len(s[0]))):
        ranked.setdefault(canonical_url(url), url)
    ranked.pop(here, None)
    return list(ranked.values())
