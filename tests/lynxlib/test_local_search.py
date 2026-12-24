"""What a local index finds and in which order, over a small hand-written one."""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from example import FILTERS as SQL_FILTERS
from local_example import LOCAL, NOW, build, record
from starlette.datastructures import QueryParams

from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import ServiceUnavailable, ValidationFailed
from lynxlib.search.filters import FilterDef, FilterSet
from lynxlib.search.local import (
    FACET_SIZE,
    Facet,
    LocalIndex,
    LocalPage,
    LocalType,
    cards,
    doc_of,
    search,
    similar,
    suggest,
)
from lynxlib.search.words import Vocabulary, distance, one_edit

GOODS = [
    record("bike-york", "Mountain Bike", "Wheels", features=["Disc Brakes", "Lights"], size=17,
           price=300),
    record("bike-leeds", "Mountain Bike", "Spokes", "Leeds", features=["Lights"], days=3, size=19),
    record("bike-old", "Classic Mountain Bike With New Tyres And Saddle", "Ancient", days=90),
    record("bike-poor", "Mountain Bike", "Nameless", "Leeds", text="poor", days=3),
    record("ebike", "Electric Bike", "Volt", "Hull", features=["Battery", "Lights"], price=900),
    record("motor", "Motorbike", "Volt", "Hull", price=2500),
    record("sofa", "Leather Sofa", "Homely", "Bath", delivery="home", price=250),
    record("couch", "Corner Couch", "Homely", "Leeds", price=80),
    record("settee", "Three Seater Settee", "Sitwell", "York"),
    record("tv", "Samsung TV", "Screens", "York", features=["Sound bar"], delivery="pickup"),
    record("television", "Portable Television", "Screens", "Hull", days=2),
    record("steel", "Delivered Steel Frame", "Forge", "Hull"),
    record("lamp", "Desk Lamp", "Shop of Bath", "York", price=12),
    record("lamp-2", "Floor Lamp", "Glow", "Bath", price=40),
    record("lamp-3", "Reading Lamp", "Glow", "Leeds", text="A lamp of brass for a kitchen"),
    *(record(f"chair-{n}", "Office Chair", "Bigstore", city, days=1)
      for n, city in enumerate(("York", "Leeds", "Hull", "Bath"), 1)),
    record("chair-5", "Office Chair", "Smallstore", "York", days=4),
    record("table", "Kitchen Table", "Oak & Co", "York", features=["Drawers"]),
]  # fmt: skip


@pytest.fixture(scope="module")
def index(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LocalIndex]:
    index = build(tmp_path_factory.mktemp("index") / "goods.sqlite", GOODS)
    yield index
    index.close()


def find(index: LocalIndex, q: str = "", sort: str = "relevance", **filters: Any) -> LocalPage:
    how = {"limit": filters.pop("limit", 100), "offset": filters.pop("offset", 0)}
    return search(index, q, LOCAL.filters.parse(filters), sort=sort, **how)


def ids(page: LocalPage) -> list[str]:
    return [item["id"] for item in page.items]


# --- ranking --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("q", "first"),
    [
        # the exact title before a longer one, new before old, good before poor
        ("mountain bike", ["bike-leeds", "bike-york"]),
        ("mountain bike york", ["bike-york"]),
        ("used mountain bikes in York", ["bike-york"]),
        ("bike", ["bike-leeds"]),
        ("corner couch", ["couch"]),
        ("leather couch", ["sofa"]),
        ("leather sofa", ["sofa"]),
        ("television", ["television", "tv"]),
        ("t.v.", ["tv", "television"]),
        ("three seater settee", ["settee"]),
        ("sofa home delivery", ["sofa"]),
        ("delivered steel", ["steel"]),
        ("size 19 bike", ["bike-leeds"]),
        ("wheels bike", ["bike-york"]),
        ("sound-bar", ["tv"]),
        ("shop of bath", ["lamp"]),
        ("lamp for the kitchen", ["lamp-3"]),
        ("moun", ["bike-leeds"]),
    ],
)
def test_the_best_come_first(index: LocalIndex, q: str, first: list[str]) -> None:
    assert ids(find(index, q))[: len(first)] == first


@pytest.mark.parametrize(
    ("q", "absent"),
    [("bike", {"motor"}), ("sofa home delivery", {"couch"}), ("shop of bath", {"lamp-2"}),
     ("size 19 bike", {"bike-york"})],
)  # fmt: skip
def test_what_does_not_match_is_left_out(index: LocalIndex, q: str, absent: set[str]) -> None:
    assert not absent & set(ids(find(index, q)))


@pytest.mark.parametrize(
    ("q", "corrected", "first"),
    [
        ("montain bike", "mountain bike", "bike-leeds"),
        ("mountian bike", "mountain bike", "bike-leeds"),
        ("electrick bike", "electric bike", "ebike"),
        ("mountain bike", None, "bike-leeds"),
        ("mounta", None, None),
    ],
)
def test_slips(index: LocalIndex, q: str, corrected: str | None, first: str | None) -> None:
    page = find(index, q)
    assert page.corrected == corrected
    if first:
        assert ids(page)[0] == first


def test_too_few_hits_bring_what_lacks_a_word(index: LocalIndex) -> None:
    found = ids(find(index, "electric bike lamp"))
    assert {"ebike", "lamp"} <= set(found)
    assert ids(find(index, "table drawers"))[0] == "table"
    assert ids(find(index, "mountain bike qqqqzz"))[0] == "bike-leeds"
    assert find(index, "qqqqzz").total == 0


def test_a_city_gives_way_before_other_wishes(index: LocalIndex) -> None:
    assert ids(find(index, "kitchen table hull"))[0] == "table"
    assert ids(find(index, "steel frame home delivery")) == ["steel"]  # better than an empty page
    assert set(ids(find(index, "couch yorkshire"))) >= {"couch", "settee"}


def test_what_the_query_says_gives_way_to_the_filter(index: LocalIndex) -> None:
    assert ids(find(index, "mountain bike york", city=["Leeds"])) == ["bike-leeds", "bike-poor"]


def test_one_shop_does_not_fill_the_top(index: LocalIndex) -> None:
    found = ids(find(index, "office chair"))
    assert "chair-5" in found[:3]
    assert set(found) == {f"chair-{n}" for n in range(1, 6)}


@pytest.mark.parametrize(
    "q",
    ['"', "'; DROP TABLE docs; --", "a AND", "NEAR(", "title:bike", "*", "bike*", "-", "()", "%",
     "\\", "\x00", "\ud800", "x" * 900, '"bike" NOT "x"', "^bike", "{x}:y", "é"],
)  # fmt: skip
def test_no_query_breaks_the_search(index: LocalIndex, q: str) -> None:
    find(index, q)
    suggest(index, q)
    assert find(index).total == len(GOODS)


# --- filters, sorts, pages, facets ----------------------------------------------------------------


def test_filters(index: LocalIndex) -> None:
    assert set(ids(find(index, city=["Bath"]))) == {"sofa", "lamp-2", "chair-4"}
    assert find(index, city=["Kingston upon Hull"]).total == find(index, city=["hull"]).total == 5
    assert ids(find(index, shop=["homel"], city=["Leeds"])) == ["couch"]
    assert ids(find(index, features="lights,battery")) == ["ebike"]
    assert ids(find(index, features=["Sound-bar"])) == ["tv"]
    assert ids(find(index, delivery=["HOME"])) == ["sofa"]
    assert ids(find(index, size=17)) == ["bike-york"]
    assert set(ids(find(index, min_price=900))) == {"ebike", "motor"}
    assert "couch" in ids(find(index, cheap=True))
    assert find(index, cheap=False).total == len(GOODS)  # a clause can limit nothing
    after = (NOW - timedelta(days=5)).date()
    assert {"bike-leeds", "chair-5"} <= set(ids(find(index, posted_after=after)))
    assert "bike-york" not in ids(find(index, posted_after=after))


def test_sorts(index: LocalIndex) -> None:
    by_price = ids(find(index, sort="price"))
    assert by_price[:4] == ["motor", "ebike", "bike-york", "sofa"]
    assert len(by_price) == len(GOODS)
    newest = ids(find(index, sort="newest"))
    assert newest[4] == "television"
    assert newest[-1] == "bike-old"


@pytest.mark.parametrize("sort", ["relevance", "newest", "price"])
def test_pages_join_up(index: LocalIndex, sort: str) -> None:
    for q in ("", "bike"):
        whole = ids(find(index, q, sort))
        parts = [ids(find(index, q, sort, limit=4, offset=n)) for n in range(0, 24, 4)]
        assert list(itertools.chain(*parts)) == whole
        assert len(set(whole)) == len(whole) == find(index, q).total


def test_facets_ignore_their_own_filter(index: LocalIndex) -> None:
    page = find(index, city=["Leeds"], shop=["Bigstore"])
    assert page.facets is not None
    assert list(page.facets) == ["city", "delivery", "shop"]
    assert dict(page.facets["city"]) == {"York": 1, "Leeds": 1, "Hull": 1, "Bath": 1}
    assert dict(page.facets["shop"])["Homely"] == 1
    everything = find(index).facets
    assert everything is not None
    assert everything["shop"][0] == ("Bigstore", 4)
    assert all(len(v) <= FACET_SIZE for v in everything.values())
    assert find(index, offset=5).facets is None


def test_facet_counts_match_the_filter(index: LocalIndex) -> None:
    page = find(index, "bike")
    assert page.facets is not None
    for name in page.facets:
        for value, count in page.facets[name]:
            assert find(index, "bike", **{name: [value]}).total == count


@pytest.mark.parametrize(
    "bad", [{"q": "x" * 1001}, {"sort": "random"}, {"limit": -1}, {"offset": -1}]
)
def test_bad_arguments(index: LocalIndex, bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationFailed):
        find(index, **bad)


# --- records that are no longer listed ------------------------------------------------------------


def test_what_is_gone_is_left_out_unless_asked_for(tmp_path: Path) -> None:
    gone = [
        record(f"gone-{n}", "Mountain Bike", "Wheels", "Bath", days=n, active=False)
        for n in range(1, 30)
    ]
    index = build(tmp_path / "goods.sqlite", [*GOODS, *gone])
    plain = build(tmp_path / "plain.sqlite", GOODS)
    try:
        for q in ("", "mountain bike", "bike lamp", "bike bath"):
            for sort in ("relevance", "newest", "price"):
                was, now = find(plain, q, sort), find(index, q, sort)
                assert (ids(now), now.total, now.facets) == (ids(was), was.total, was.facets)
        everything = find(index, include_inactive=True)
        assert everything.total == len(GOODS) + len(gone)
        assert everything.facets is not None
        assert everything.facets["shop"][0] == ("Wheels", 30)
        found = find(index, "mountain bike bath", include_inactive=True).items
        assert [i["active"] for i in found[:2]] == [False, False]
        assert suggest(index, "whee") == suggest(plain, "whee")
        with index.use() as view:
            doc = doc_of(view, "chair-5")
            assert doc is not None
            assert all(c["active"] for c in similar(view, doc, closeness=lambda a, b: 0.0))
    finally:
        index.close()
        plain.close()


# --- one record, suggestions ----------------------------------------------------------------------


def test_similar(index: LocalIndex) -> None:
    with index.use() as view:
        doc = doc_of(view, "bike-york")
        assert doc is not None
        assert [c["id"] for c in cards(view.con, [doc])] == ["bike-york"]
        found = similar(view, doc, closeness=lambda a, b: 0.3 * (b["city"] == "Leeds"))
        assert {c["id"] for c in found[:2]} == {"bike-poor", "bike-leeds"}
        assert "bike-york" not in [c["id"] for c in found]
        assert len(similar(view, doc, closeness=lambda a, b: 0.0, most=1)) == 1
        assert doc_of(view, "nope") is None
        assert similar(view, 10_000, closeness=lambda a, b: 0.0) == []


@pytest.mark.parametrize(
    ("q", "kind", "text"),
    [
        ("mou", "title", "Mountain Bike"),
        ("lig", "feature", "Lights"),
        ("big", "shop", "Bigstore"),
        ("lee", "city", "Leeds"),
        ("kingston", "city", "Hull"),
        ("seater set", "title", "Three Seater Settee"),
        ("mountian", "title", "Mountain Bike"),
        ("", None, None),
        ("zzz", None, None),
    ],
)
def test_suggest(index: LocalIndex, q: str, kind: str | None, text: str | None) -> None:
    found = suggest(index, q)
    assert len(found) <= 8
    assert {"kind": kind, "text": text} in found if kind else found == []


def test_an_empty_index_and_none(tmp_path: Path) -> None:
    index = build(tmp_path / "goods.sqlite", [])
    page = find(index, "mountain bike york", size=3)
    assert (page.items, page.total) == ([], 0)
    assert suggest(index, "bike") == []
    index.close()
    missing = LocalIndex(tmp_path / "missing.sqlite", LOCAL, FixedClock(NOW))
    assert not missing.refresh()
    assert missing.version == "none"
    with pytest.raises(ServiceUnavailable):
        find(missing)


# --- the type, its words and its filters ----------------------------------------------------------


def _type(**over: Any) -> LocalType:
    given: dict[str, Any] = {
        "filters": FilterSet(()), "words": Vocabulary(), "facets": (), "spread": "shop",
        "tags": "feature",
    }  # fmt: skip
    return LocalType(**given | over)


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"spread": "title"}, "columns"),
        ({"groups": ("a b",)}, "columns"),
        ({"sorts": {"newest": "price"}}, "built in"),
        ({"filters": SQL_FILTERS}, "without a local clause"),
        ({"words": Vocabulary(meant={"cheap": ("cheap", True)})}, "do not exist"),
        ({"words": Vocabulary(numbers=((re.compile("(1)"), "size"),))}, "do not exist"),
        ({"facets": (Facet("city", aliases={"york": "York"}),)}, "do not exist"),
    ],
)
def test_a_type_is_checked(over: dict[str, Any], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        _type(**over)


def test_tokens() -> None:
    words = LOCAL.words
    assert words.tokens("Café T.V., sound-bar & 2 chairs") == [
        "cafe", "tv", "soundbar", "2", "chairs",
    ]  # fmt: skip
    assert words.tokens(None) == []
    assert words.key("Sound Bar") == words.key("soundbar") == "soundbar"
    known = words.phrases(["Sound bar", "Disc Brakes", "Lights"])
    assert words.find("With lights, a sound-bar; LIGHTS", known) == ["Lights", "Sound bar"]
    assert words.find("lights and a sound bar", known, most=1) == ["Lights"]


def test_title_key() -> None:
    assert LOCAL.title_key("Mountain Bike, Leeds (REF10023)") == "mountain bike"
    assert LOCAL.title_key("Leeds") == "leeds"  # not nothing


def test_spelling() -> None:
    assert {"bke", "biike", "bkie", "bake"} <= one_edit("bike")
    assert [distance("bike", w) for w in ("bike", "bkie", "bikes", "lake")] == [0, 1, 1, 2]


def test_names_keep_their_commas_and_values_are_read() -> None:
    filters = LOCAL.filters
    query = QueryParams("shop=Oak, Pine %26 Co&shop= Glow &features=a,b&size=5")
    assert filters.from_query(query.getlist) == {
        "shop": ["Oak, Pine & Co", "Glow"], "features": ["a", "b"], "size": 5,
    }  # fmt: skip
    assert filters.parse({"shop": "Oak, Pine"}) == {"shop": ["Oak, Pine"]}
    assert filters.parse({"shop": ["", " "]}) == {}
    assert filters.json_schema()["properties"]["shop"]["type"] == "array"
    with pytest.raises(ValidationFailed, match="'size' must be from 1 to 60"):
        filters.parse({"size": 61})
    with pytest.raises(ValidationFailed):
        filters.parse({"shop": [1]})
    dropped = FilterSet((FilterDef("x", "str", "x", read=lambda _value: None),))
    assert dropped.parse({"x": "a"}) == {}


def test_a_filter_without_an_sql_clause_does_not_widen_a_query() -> None:
    from example import Listing

    with pytest.raises(ValueError, match="no SQL clause"):
        LOCAL.filters.where({"size": 5}, Listing)


def test_a_date_is_midnight_in_utc(tmp_path: Path) -> None:
    midnight = datetime(2026, 1, 2, tzinfo=UTC)
    index = build(
        tmp_path / "goods.sqlite",
        [record("on", "Lamp", posted=midnight),
         record("before", "Chair", posted=midnight - timedelta(seconds=1))],
    )  # fmt: skip
    assert ids(find(index, posted_after="2026-01-02")) == ["on"]
    index.close()
