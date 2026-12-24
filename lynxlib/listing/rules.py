"""The words of one subject, which tell its listing from the rest of a site."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Literal

Record = dict[str, Any]


@dataclass(frozen=True)
class KeyField:
    """A field of a record, by the names its key may have in JSON.

    `names` come best first, in lower case without punctuation. `kind` is what the value must be:
    "place" (words, or an object with a city), "value" (text or a number), "text", "texts" (text or
    a list, joined by commas) or "names" (a list, kept as one).
    """

    names: tuple[str, ...]
    kind: Literal["place", "value", "text", "texts", "names"] = "value"


@dataclass(frozen=True)
class CardFact:
    """A field that `pattern` finds in a line of at most `max_chars` beside a record's link."""

    name: str
    pattern: re.Pattern[str]
    max_chars: int = 200


@dataclass(frozen=True, eq=False)
class ListingRules:
    """What the records are called, in a site's words, addresses and JSON keys.

    Those without a default are the subject's own. Patterns are searched for, but
    `generic_title` must match the whole title. Records get the keys "title", "url", `id_field`,
    those of `fields` and `card_facts`, and "description" where the listing has the whole text.
    """

    nouns: str  # alternatives of a regular expression: r"courses?|class(?:es)?"
    record_word: re.Pattern[str]  # in the address of a record's page
    section_word: re.Pattern[str]  # in the address of the part of a site that lists records
    record_key: re.Pattern[str]  # in the name of a JSON array of records, or its request's path
    other_path: re.Pattern[str]  # in addresses that are no record's: articles, categories
    listing_link: re.Pattern[str]  # the words of a link to the listing: "View all courses"
    listing_path: re.Pattern[str]  # the path of the listing: "/courses"
    list_title: re.Pattern[str]  # titles of lists, not of records: "12 courses in Pune"
    id_field: str  # the key of a record's id
    id_keys: tuple[str, ...]  # the names the id may have in JSON, best first, as in `KeyField`
    title_keys: tuple[str, ...] = ("title", "displayname", "name")
    url_keys: tuple[str, ...] = (
        "url", "absoluteurl", "canonicalurl", "detailurl", "detailsurl", "permalink", "link",
        "href", "path", "externalurl", "publicurl",
    )  # fmt: skip
    fields: Mapping[str, KeyField] = field(default_factory=dict)

    # What says that an array holds records, and not people, offices or articles. Three signs are
    # needed. `record_key` in its name and `record_word` in most addresses are one each.
    sure_title_keys: tuple[str, ...] = ()  # a title key that only a record has: one sign
    evidence_fields: tuple[frozenset[str], ...] = ()  # one sign for each group with a field found
    evidence_keys: tuple[re.Pattern[str], ...] = ()  # one sign for each that matches a key's name
    # Arrays that hold records, but not the ones the page lists.
    side_array: re.Pattern[str] = re.compile(
        "expired|closed|similar|related|recommend|recent|featured|saved", re.I
    )
    facet_array: re.Pattern[str] = re.compile(
        r"locations?$|offices?$|categor|departments?$|filters?|facet|buckets", re.I
    )
    text_key: re.Pattern[str] = re.compile("description|overview|content|summary|aboutthe", re.I)
    # Of those, the ones that say the most: a text without any is not the whole.
    main_text_key: re.Pattern[str] = re.compile("description|overview|content", re.I)
    total_keys: tuple[str, ...] = (
        "totalcount", "totalresults", "totalhits", "totalrecords", "totalitems", "totalelements",
        "total", "numfound", "nbhits", "found", "recordcount", "resultcount", "count",
    )  # fmt: skip

    # In the page itself: the query parameter with a record's id, titles that are only a button's
    # words, and the class of a title that is no link.
    id_param: re.Pattern[str] = re.compile("^id$|^pid$", re.I)
    generic_title: re.Pattern[str] = re.compile(
        r"(?:(?:view|see|read|learn|know|show|explore)(?: the)?(?: full)?(?: more| details?)*"
        r"|details?|more(?: info(?:rmation)?)?|share|save|open|link|click here"
        r"|home|next|previous|back|new)[\s›»>→.]*",
        re.I,
    )
    title_class: re.Pattern[str] = re.compile("title|name", re.I)
    card_facts: tuple[CardFact, ...] = ()
    time_field: str | None = None  # the field that a card's <time datetime="..."> gives
    place_label: re.Pattern[str] = re.compile(
        r"^(?:locations?|city|office|place)\b\s*[:\-–]?\s*", re.I
    )

    schema_type: str | None = None  # schema.org's name for a record, with `schema_record`
    # Reads one such object, given the page's address for relative links. {} if it is of no use.
    schema_record: Callable[[dict[str, Any], str], Record] | None = None

    @cached_property
    def place_field(self) -> str | None:
        """The field that holds the place."""
        return next((name for name, f in self.fields.items() if f.kind == "place"), None)

    @cached_property
    def place_keys(self) -> frozenset[str]:
        """The names a place may have in JSON; its value is read whole."""
        return frozenset(self.fields[self.place_field].names if self.place_field else ())

    @cached_property
    def shown_total(self) -> re.Pattern[str]:
        """The count in "Showing 1-10 of 42 courses", in one of three groups."""
        return re.compile(
            rf"\b(?:of|all|found|showing)?\s*(\d[\d,]{{0,6}})\s+(?:\w+\s+){{0,2}}"
            rf"(?:{self.nouns}|results?)\b"
            rf"|\b(?:{self.nouns}|results?)\s*\(\s*(\d[\d,]{{0,6}})\s*\)"
            r"|\d+\s*(?:-|–|to)\s*\d+\s+of\s+(\d[\d,]*)",
            re.I,
        )

    @cached_property
    def more_button(self) -> re.Pattern[str]:
        """The whole text of a control that shows further records."""
        return re.compile(
            rf"(?:load|show|view|see)\s+(?:\w+\s+)?more(?:\s+(?:{self.nouns}|results))?"
            rf"|more\s+(?:{self.nouns}|results)|next(?:\s+page)?\W*",
            re.I,
        )
