"""Neutral `ListingRules`, for sites that list courses."""

from __future__ import annotations

import re
from typing import Any

from lynxlib.documents import clean_text
from lynxlib.fetch import absolute_url
from lynxlib.listing.rules import CardFact, KeyField, ListingRules, Record

NOUNS = r"courses?|class(?:es)?"


def read_course(node: dict[str, Any], base: str) -> Record:
    title = clean_text(node.get("name"))
    url = absolute_url(base, node.get("url"))
    return ({"title": title} | ({"url": url} if url else {})) if title else {}


COURSES = ListingRules(
    nouns=NOUNS,
    record_word=re.compile(rf"(?<![a-z])(?:{NOUNS})(?![a-z])", re.I),
    section_word=re.compile("course|learn|study", re.I),
    record_key=re.compile("course|class", re.I),
    other_path=re.compile("blog|news|event|categor|teams?(?:/|$)|benefit", re.I),
    listing_link=re.compile(rf"\b(?:view|see|all|open)\b.*\b(?:{NOUNS})\b", re.I),
    listing_path=re.compile(r"(?:^|/)(?:courses|open-classes)/?$", re.I),
    list_title=re.compile(rf"^\W*\d+\s+(?:{NOUNS})\b|^(?:all|view)\b.*\b(?:{NOUNS})\W*$", re.I),
    id_field="course_id",
    id_keys=("courseid", "id"),
    title_keys=("coursetitle", "title", "displayname", "name"),
    fields={
        "location": KeyField(("location", "locations", "office", "city"), "place"),
        "start": KeyField(("startdate", "createdat")),
        "mode": KeyField(("mode",), "texts"),
        "price": KeyField(("price",), "text"),
        "topics": KeyField(("topics",), "names"),
    },
    sure_title_keys=("coursetitle",),
    evidence_fields=(frozenset({"location"}), frozenset({"mode"})),
    evidence_keys=(re.compile("^course"), re.compile("^startdate$")),
    card_facts=(
        CardFact("mode", re.compile(r"(?:full|part)[\s-]?time", re.I), 39),
        CardFact("start", re.compile(r"\A(?:starts|began) .{0,40}\Z", re.I)),
    ),
    time_field="start",
    schema_type="Course",
    schema_record=read_course,
)
