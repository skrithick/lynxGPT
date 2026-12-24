"""Cities named in free text, and places written as JSON."""

from __future__ import annotations

from typing import Any

import pytest

from lynxlib.documents import address_text, canonical_city, cities, parse_country, place_text
from lynxlib.documents.places import CITY_NAMES


@pytest.mark.parametrize(
    ("location", "found"),
    [
        ("Bangalore, Karnataka, India", ("Bengaluru",)),
        ("Bengalūru, Karnātaka", ("Bengaluru",)),
        ("IND-Pune-EON", ("Pune",)),
        ("Bangalore_Office 2", ("Bengaluru",)),
        ("IN, KA, Bengaluru", ("Bengaluru",)),
        ("Gurgaon / Bombay", ("Gurugram", "Mumbai")),
        ("HYD/BLR/GGM", ("Hyderabad", "Bengaluru", "Gurugram")),
        ("Chennai; Calcutta; Trivandrum", ("Kolkata", "Chennai", "Thiruvananthapuram")),
        ("New Delhi, Delhi NCR", ("Delhi",)),
        ("Navi Mumbai(MA)", ("Navi Mumbai",)),
        ("NaviMumbai", ("Navi Mumbai",)),
        ("Greater Noida, UP", ("Greater Noida",)),
        ("Whitefield, Bengaluru", ("Bengaluru",)),
        ("Goa", ("Goa",)),
        ("Anand, Gujarat", ("Anand",)),
        ("Anand Nagar, Mumbai", ("Mumbai",)),
        ("Kota - Rajasthan", ("Kota",)),
        ("Remote - India", ()),
        ("Punebari", ()),
        ("Karnataka", ()),
        ("", ()),
        (None, ()),
    ],
)
def test_cities(location: str | None, found: tuple[str, ...]) -> None:
    assert sorted(cities(location)) == sorted(found)


def test_cities_keep_their_order() -> None:
    assert cities("Pune | Bangalore | Pune") == ("Pune", "Bengaluru")


def test_canonical_city() -> None:
    assert canonical_city("  bombay ") == "Mumbai"
    assert canonical_city("New-Delhi") == "Delhi"
    assert canonical_city("sagar") == "Sagar"
    assert canonical_city("Pune office") is None
    assert canonical_city("") is None


@pytest.mark.parametrize(
    "location",
    [
        "Winston-Salem",
        "Store 01099 Winston Salem NC",
        "Salem VA",
        "Tuscan Village, Salem, NH 03079",
        "Salem, New Hampshire",
        "Madras, Oregon",
        "Calcutta, OH 43920",
        "Austin, TX; Salem, OR 97301",
    ],
)
def test_an_american_town_is_not_the_indian_city(location: str) -> None:
    assert parse_country(location, prefer="IN") == "US"
    assert cities(location) == ()


@pytest.mark.parametrize(
    ("location", "found"),
    [
        ("Salem", ("Salem",)),
        ("Salem, Tamil Nadu", ("Salem",)),
        ("Salem, TN 636001", ("Salem",)),
        ("Delhi, New York", ("Delhi",)),
        ("Winston-Salem, NC; Pune", ("Pune",)),
        ("New Delhi, DL", ("Delhi",)),
        ("Bombay, Maharashtra, India", ("Mumbai",)),
    ],
)
def test_the_indian_city_stays(location: str, found: tuple[str, ...]) -> None:
    assert parse_country(location, prefer="IN") == "IN"
    assert cities(location) == found


def test_every_spelling_leads_to_a_city() -> None:
    assert CITY_NAMES["bombay"] == "Mumbai"
    assert all(canonical_city(name) == city for name, city in CITY_NAMES.items())


@pytest.mark.parametrize(
    ("location", "prefer", "expected"),
    [
        ("Salem, NH 03079; Pune", None, "US"),  # the first that is recognised
        ("Salem, NH 03079; Pune", "IN", "IN"),
        ("London; Salem, Oregon", "US", "US"),
        ("London\uff1bPune", "IN", "IN"),  # a full-width semicolon separates too
    ],
)
def test_an_american_town_among_several_places(
    location: str, prefer: str | None, expected: str
) -> None:
    assert parse_country(location, prefer=prefer) == expected


# --- places in JSON -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Pune, India", "Pune, India"),
        ([{"city": "Pune", "country": {"name": "India"}}, {"name": "Kochi"}], "Pune, India; Kochi"),
        ({"address": {"addressLocality": "Pune", "addressCountry": "IN"}}, "Pune, IN"),
        ({"City": "Singapore", "country": "Singapore"}, "Singapore"),
        (["Pune", "Pune"], "Pune"),
        ([1, None, {}], None),
        ("https://example.org/pune", None),
        ("/places/pune", None),
        ("$3a", None),
        ("x" * 400, "x" * 300),
    ],
)
def test_place_text(value: object, expected: str | None) -> None:
    assert place_text(value) == expected


def test_place_text_of_endless_nesting() -> None:
    value: Any = "Pune"
    for _ in range(5000):
        value = [value]
    assert place_text(value) is None


def test_address_text_reads_only_the_keys_of_an_address() -> None:
    assert address_text({"city": "Pune", "state": "MH", "country": "India"}) == "Pune, MH, India"
    assert address_text({"name": "Head office"}) is None
