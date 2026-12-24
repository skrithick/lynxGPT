"""Listings of second-hand goods in a local index, for the tests of `search.local` and of what
builds on it. A listing's `company` is its shop, and its `skills` are what it comes with."""

from __future__ import annotations

import itertools
import re
import sqlite3
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from example import Listing
from sqlalchemy import select

from lynxlib.core.clock import FixedClock
from lynxlib.search.filters import FilterDef, FilterSet
from lynxlib.search.local import (
    Facet,
    LocalIndex,
    LocalType,
    View,
    at_least,
    has_tags,
    name_contains,
    one_of,
    since,
)
from lynxlib.search.local_sync import LocalDoc, LocalSource, LocalStore
from lynxlib.search.words import Vocabulary

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
CITIES = {"york": "York", "leeds": "Leeds", "hull": "Hull", "kingston upon hull": "Hull",
          "bath": "Bath", "yorkshire": "York"}  # fmt: skip


def _size(value: int, view: View) -> int:
    return view.index.values("size").get(value, 0)


def _cheap(wanted: bool, view: View) -> int | None:
    return view.index.full & ~view.index.at_least("price", 100) if wanted else None


def _sizes(value: int) -> int:
    if not 1 <= value <= 60:
        raise ValueError("from 1 to 60")
    return value


LOCAL = LocalType(
    filters=FilterSet(
        (
            FilterDef("shop", "names", "Shop name contains", local=name_contains),
            FilterDef(
                "city",
                "names",
                "Any of these cities",
                local=one_of("city", lambda v: CITIES.get(v.lower())),
            ),
            FilterDef("delivery", "str_list", "home or pickup", local=one_of("delivery")),
            FilterDef("features", "str_list", "Has all of these", local=has_tags),
            FilterDef("posted_after", "date", "Posted since", local=since),
            FilterDef("min_price", "int", "Costs this or more", local=at_least("price")),
            FilterDef("size", "int", "Of this size", local=_size, read=_sizes),
            FilterDef(
                "cheap", "bool", "Under 100 only", local=_cheap
            ),
        )
    ),
    words=Vocabulary(
        joined=(("t.v", r"\bt\.v\b\.?", "tv"), ("sound", r"\bsound[ -]bar\b", "soundbar")),
        stop=frozenset(["a", "the", "in", "for", "with", "and", "used", "sale"]),
        synonyms=(("sofa", "couch", "three seater settee"), ("tv", "television")),
        meant={"home delivery": ("delivery", "home"), "delivered": ("delivery", "home"),
               "cheap": ("cheap", True)},
        unless={"delivered": frozenset({"steel"})},
        numbers=((re.compile(r"\bsize (\d{1,2})\b"), "size"),),
    ),
    facets=(
        Facet("city", many=True, aliases=CITIES, wide={"yorkshire": ("York", "Leeds", "Hull")}),
        Facet("delivery"),
    ),
    spread="shop",
    tags="feature",
    groups=("size",),
    sorts={"price": "price"},
)  # fmt: skip


class ListingSource(LocalSource):
    """Two listings of one shop with the same title and text are one result."""

    version = "1"
    table = Listing.__table__  # type: ignore[assignment]
    columns = (
        "title", "shop", "city", "features", "text", "price", "size", "delivery", "posted",
        "first_seen", "active",
    )  # fmt: skip
    schema = "CREATE INDEX records_text ON records (text);"

    async def fetch(self, s: Any, ids: list[str]) -> list[Sequence[object]]:
        rows = await s.scalars(select(Listing).where(Listing.id.in_(ids)))
        return [
            record(
                r.id, r.title, r.company, r.location or "", updated=r.updated_at,
                features=tuple(r.skills), text=r.description or "",
                price=None if r.salary_min is None else int(r.salary_min),
                posted=r.posted_at or r.first_seen_at, seen=r.first_seen_at, active=r.is_active,
            )
            for r in rows
        ]  # fmt: skip

    def docs(self, con: sqlite3.Connection) -> Iterator[LocalDoc]:
        cursor = con.cursor()
        cursor.row_factory = sqlite3.Row
        rows = cursor.execute(
            "SELECT r.* FROM dirty x CROSS JOIN records r ON r.family = x.family"
            " AND r.title_key = x.title_key WHERE r.title <> 'hidden'"
            " ORDER BY r.family, r.title_key, r.text, r.id"
        )
        for _, group in itertools.groupby(
            rows, key=lambda r: (r["family"], r["title_key"], r["text"])
        ):
            same = list(group)
            live = [r for r in same if r["active"]]
            r = max(live or same, key=lambda r: r["posted"])
            cities = list(dict.fromkeys(x["city"] for x in live or same if x["city"]))
            features = r["features"].split(";") if r["features"] else []
            yield LocalDoc(
                key=r["id"], family=r["family"], title=r["title"], title_key=r["title_key"],
                stamp=r["posted"], first_seen=min(x["first_seen"] for x in same),
                card={"id": r["id"], "title": r["title"], "shop": r["shop"], "cities": cities,
                      "price": r["price"], "copies": len(live or same), "active": bool(live)},
                facts={"shop": r["shop"], "city": cities, "delivery": r["delivery"],
                       "size": r["size"], "price": r["price"]},
                records=[x["id"] for x in same], tags=features, names=r["shop"],
                context=" ".join(cities), summary=r["text"], active=bool(live),
                boost=0.7 if r["text"] == "poor" else 1.0,
                ready=min(x["first_seen"] for x in same),
            )  # fmt: skip


_count = itertools.count()


def record(
    id: str,
    title: str,
    shop: str = "Acme",
    city: str = "York",
    *,
    features: Sequence[str] = (),
    text: str | None = None,
    price: int | None = None,
    size: int | None = None,
    delivery: str | None = None,
    days: float = 10,
    posted: datetime | None = None,
    seen: datetime | None = None,
    updated: datetime | None = None,
    active: bool = True,
) -> Sequence[object]:
    """A row as `fetch` gives it. Without a `text` it repeats no other."""
    at = posted or NOW - timedelta(days=days)
    return (
        id, updated or at, shop.lower(), LOCAL.title_key(title), title, shop,
        CITIES.get(city.lower(), city) or None, ";".join(features),
        f"t{next(_count)}" if text is None else text, price, size, delivery, int(at.timestamp()),
        int((seen or at).timestamp()), active,
    )  # fmt: skip


def build(path: Path, rows: list[Sequence[object]], now: datetime = NOW) -> LocalIndex:
    """An index of these rows, loaded."""
    building = path.with_name(f"{path.stem}-1.building")
    store = LocalStore(building, LOCAL, ListingSource(), building=True)
    store.save(rows)
    store.finish(now, changed=True)
    store.close()
    building.rename(building.with_suffix(path.suffix))
    index = LocalIndex(path, LOCAL, FixedClock(now))
    assert index.refresh()
    return index
