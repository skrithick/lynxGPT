"""What counts as a listing on a page, and what must not."""

from __future__ import annotations

import json
from typing import Any

import pytest
from course_rules import COURSES

from lynxlib.listing.find import Found, best_listing, dedupe, has_more
from lynxlib.listing.links import is_record_address, link_group, listing_links
from lynxlib.listing.page import Page
from lynxlib.listing.paging import bigger, named_pager, next_link, page_rule, pagers, reply_next
from lynxlib.listing.source import PageSource, Reply

URL = "https://learn.acme.com/courses"
LONG = "You will read, write and build the things that our members use every day. " * 10


def page(body: str, url: str = URL) -> Page:
    return Page.of(PageSource(url, f"<html><body>{body}</body></html>"))


def listing(body: str, replies: list[Reply] | None = None) -> Found | None:
    return best_listing(page(body), replies or [], COURSES)


def card(n: int, title: str, where: str) -> str:
    return (
        f'<li class="row"><h3><a href="/courses/{n}">{title}</a></h3>'
        f'<span class="loc">{where}</span><a href="/courses/{n}">View details</a></li>'
    )


def titles(found: Found | None) -> list[str]:
    return [r["title"] for r in found.records] if found else []


# --- HTML cards ---


def test_cards_give_title_place_and_address() -> None:
    found = listing("<ul>" + card(1001, "Pottery", "Pune, India") + card(1002, "Cooking", "Paris"))
    assert found is not None
    assert found.records == [
        {
            "title": "Pottery",
            "url": "https://learn.acme.com/courses/1001",
            "course_id": "https://learn.acme.com/courses/1001",
            "location": "Pune, India",
        },
        {
            "title": "Cooking",
            "url": "https://learn.acme.com/courses/1002",
            "course_id": "https://learn.acme.com/courses/1002",
            "location": "Paris",
        },
    ]


def test_a_link_around_a_whole_card_is_titled_by_its_heading() -> None:
    body = "".join(
        f'<a href="/course/{n}/x"><h2>Weaving {w}</h2><p>Starts in May</p><p>Full-time</p></a>'
        for n, w in ((501, "One"), (502, "Two"))
    )
    found = listing(body)
    assert titles(found) == ["Weaving One", "Weaving Two"]
    assert found is not None
    assert found.records[0]["mode"] == "Full-time"
    assert found.records[0]["start"] == "Starts in May"


def test_a_place_by_its_class_and_a_date_by_its_tag() -> None:
    found = listing(
        '<div><a href="/courses/1001">Pottery</a><p class="place">Office: Zorbville</p>'
        '<time datetime="2026-12-01">soon</time></div>'
    )
    assert found is not None
    assert found.records[0]["location"] == "Zorbville"
    assert found.records[0]["start"] == "2026-12-01"


@pytest.mark.parametrize(
    "body",
    [
        '<a href="/learn/life">Life at Acme</a><a href="/learn/benefits">Benefits</a>'
        '<a href="/learn/teams">Our teams</a><a href="/learn/students">Students</a>',
        '<a href="/blog/2026/12345-course">How we teach</a><a href="/news/99887">We won</a>',
        '<a href="/courses/category/1201">Crafts</a><a href="/courses/category/1202">Food</a>',
        '<nav><a href="/courses/1001">Pottery</a><a href="/courses/1002">Cooking</a></nav>',
        '<a href="/courses/crafts">12 courses</a><a href="/courses/food">View all courses</a>',
        "",
    ],
)
def test_menus_articles_and_categories_are_no_records(body: str) -> None:
    assert listing(body) is None


def test_main_inside_a_nav_left_open_still_counts() -> None:
    body = "<nav><ul><li><main><ul>" + card(1001, "Pottery", "Pune") + "</ul></main>"
    assert titles(listing(body)) == ["Pottery"]


# --- JSON ---


def next_data(props: Any) -> str:
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(props)}</script>'


def test_embedded_records_take_their_address_from_the_links_on_the_page() -> None:
    rows: list[dict[str, Any]] = [
        {
            "data": {"courseText": {"webDescription": f"<p>{LONG}</p>"}},
            "id": 2000 + n,
            "displayName": f"Pottery {n}",
            "office": [{"name": "Hyderabad"}, {"name": "Bengaluru"}],
        }
        for n in range(6)
    ]
    hidden = [{**r, "id": r["id"] + 500, "displayName": "Secret"} for r in rows * 3]
    links = "".join(f'<a href="/learn/pottery-{n}-{2000 + n}">Pottery {n}</a>' for n in range(4))
    found = listing(links + next_data({"expiredCourses": hidden, "openCourses": rows}))
    assert found is not None
    assert len(found.records) == 6
    last = found.records[-1]
    assert last["url"] == "https://learn.acme.com/learn/pottery-5-2005"  # not on the page
    assert last["course_id"] == "2005"
    assert last["location"] == "Hyderabad; Bengaluru"
    assert "every day" in last["description"]


def test_the_fields_of_a_record() -> None:
    row = {
        "courseId": 7001,
        "courseTitle": "Pottery &amp; more",
        "url": "/courses/7001",
        "city": "Pune",
        "country": "India",
        "startDate": "2027-01-05",
        "mode": ["Evening", "Online"],
        "price": "$3a",
        "topics": ["Clay", {"name": "Glaze"}, 3],
        "description": "A teaser of the course that is too short to be the whole text.",
    }
    reply = Reply("https://api.acme.com/v1/list", "GET", None, {"data": [row], "total": "1"})
    found = listing("Pottery & more", [reply])
    assert found is not None
    assert found.records == [
        {
            "title": "Pottery & more",
            "url": "https://learn.acme.com/courses/7001",
            "course_id": "7001",
            "location": "Pune, India",
            "start": "2027-01-05",
            "mode": "Evening, Online",
            "topics": ["Clay", "Glaze"],
        }
    ]
    assert (found.rows, found.total) == (1, 1)


def test_records_nested_in_groups_are_read_together() -> None:
    def row(n: int) -> dict[str, Any]:
        return {"courseId": n, "title": f"T{n} class", "url": f"/course/{n}", "city": "Pune"}

    data = {"schools": [{"courses": [row(100), row(101)]}, {"courses": [row(102)]}]}
    reply = Reply("https://api.acme.com/v1/list", "GET", None, data)
    found = listing("T100 class", [reply])
    assert found is not None
    assert len(found.records) == 3
    assert found.source is reply
    assert found.shown
    unseen = listing("Another page", [reply])
    assert unseen is not None
    assert not unseen.shown


def test_two_replies_of_one_kind_are_one_listing() -> None:
    def reply(host: str, first: int) -> Reply:
        rows = [
            {"id": str(n), "courseTitle": f"Craft {n}", "url": f"/courses/{n}", "city": "Pune"}
            for n in range(first, first + 2)
        ]
        return Reply(f"https://{host}/courses", "GET", None, {"data": rows})

    found = listing("Craft 500 Craft 600", [reply("in.acme.com", 500), reply("eu.acme.com", 600)])
    assert titles(found) == ["Craft 500", "Craft 501", "Craft 600", "Craft 601"]


@pytest.mark.parametrize(
    "row",
    [
        {"name": "Asha Rao", "title": "Head of Crafts", "location": "Pune", "url": "/team/asha"},
        {"name": "Pune", "city": "Pune", "courseCount": 4, "url": "/courses/pune"},
        {"title": "Open day", "location": "Delhi", "date": "2026-01-01", "url": "/events/1"},
        {"title": "How we teach", "publishedAt": "2026-01-01", "url": "/blog/how"},
        {"title": "Courses", "path": "/en/courses", "target": None},
    ],
)
def test_people_offices_events_and_menus_are_no_records(row: dict[str, Any]) -> None:
    varied = [{**row, "url": f"{row.get('url')}-{n}"} for n in range(4)]
    assert listing(next_data({"items": varied})) is None


@pytest.mark.parametrize(
    "html", ["", "<", "\x00<a href='http://[bad'>x</a>", "<?xml encoding='x'?>"]
)
def test_odd_pages_do_not_crash(html: str) -> None:
    replies = [Reply(URL, "GET", None, [[], {}, None, {"a": [1]}])]
    assert best_listing(Page.of(PageSource(URL, html)), replies, COURSES) is None


def test_schema_data() -> None:
    nodes = [{"@type": "Course", "name": f"Pottery {n}", "url": f"/x/{n}"} for n in range(2)]
    data = json.dumps([*nodes, {"@type": "Course", "name": "No address"}])
    found = listing(f'<script type="application/ld+json">{data}</script>')
    assert found is not None
    assert found.records[1] == {
        "title": "Pottery 1",
        "url": "https://learn.acme.com/x/1",
        "course_id": "https://learn.acme.com/x/1",
    }


def test_records_are_joined_by_id_and_by_address() -> None:
    first = {"title": "A", "url": f"{URL}/1?utm_source=x", "course_id": "1"}
    found = Found([first], "course_id", total=100)
    routed = {"title": "C", "url": f"{URL}#/item/3", "course_id": "3"}
    again = [
        {"title": "A", "url": f"{URL}/other", "course_id": "1"},
        {"title": "A", "url": f"{URL}/1", "course_id": f"{URL}/1"},
    ]
    assert found.add([*again, routed]) == 1
    assert found.records == [first, routed]
    assert dedupe([first, again[0]], "course_id") == [first]
    found.judge()
    assert not found.complete


# --- further pages ---


def test_a_nested_offset_turns_and_the_rest_of_the_body_stays() -> None:
    body = json.dumps({"q": {"start": 0, "size": 8, "country": "IND"}})
    request = Reply("https://a.com/search", "POST", body, None, {"content-type": "x"})
    assert bigger(request, 7) is None  # a page that is not full
    big = bigger(request, 8)
    assert big is not None
    assert json.loads(big.body or "")["q"] == {"start": 0, "size": 100, "country": "IND"}
    [pager] = pagers(big, 100)
    turned = pager.turn(big, 2)
    assert turned.method == "POST"
    assert turned.headers == {"content-type": "x"}
    assert json.loads(turned.body or "")["q"] == {"start": 200, "size": 100, "country": "IND"}


def test_query_and_form_pagers() -> None:
    query = Reply("https://a.com/x?page=1&c=IN", "GET", None, None)
    [pager] = pagers(query, 10)
    assert pager.turn(query, 1).url == "https://a.com/x?page=2&c=IN"
    form = Reply("https://a.com/x", "POST", "startIndex=0&k=a+b", None)
    [pager] = pagers(form, 10)
    assert pager.turn(form, 1).body == "k=a+b&startIndex=10"
    plain = Reply("https://a.com/x", "GET", None, None)
    assert not named_pager(plain)
    assert [p.path for p in pagers(plain, 10)] == [("page",), ("offset",)]


@pytest.mark.parametrize(
    ("first", "second", "third"),
    [
        ("https://a.com/j?c=IN", "https://a.com/j?c=IN&page=2", "https://a.com/j?c=IN&page=3"),
        ("https://a.com/j", "https://a.com/j?from=10", "https://a.com/j?from=20"),
        ("https://a.com/j/", "https://a.com/j/page/2/", "https://a.com/j/page/3/"),
        ("https://a.com/j?k=IN", "https://a.com/j&p=2", "https://a.com/j?k=IN&p=3"),
        ("https://a.com/j?k=IN", "https://a.com/j?p=2", "https://a.com/j?k=IN&p=3"),
    ],
)
def test_page_rules(first: str, second: str, third: str) -> None:
    rule = page_rule(first, second)
    assert rule is not None
    assert rule(2) == third


def test_next_link_and_total() -> None:
    body = "".join(card(1000 + n, f"Craft {n} x", "Pune") for n in range(3))
    text = f'<p>Showing 1-3 of 42 courses</p><ul>{body}</ul><a href="?page=2" rel="next">2</a>'
    assert next_link(page(text)) == URL + "?page=2"
    found = listing(text)
    assert found is not None
    assert found.total == 42


def test_more_buttons_and_the_next_page_of_a_reply() -> None:
    assert has_more(page("<button>Load more courses</button>"), COURSES)
    assert not has_more(page("<button disabled>Load more</button><a href='/x'>More</a>"), COURSES)
    assert reply_next({"links": {"next": "/v1?c=2"}}, "https://a.com/v1") == "https://a.com/v1?c=2"
    assert reply_next([1], "https://a.com") is None


# --- addresses ---


def test_addresses() -> None:
    assert is_record_address("https://a.com/en/courses/12345/pottery", COURSES)
    assert not is_record_address("https://a.com/blog/courses/12345", COURSES)
    assert not is_record_address("https://a.com/courses/2026", COURSES)
    assert link_group("https://a.com/x?id=1234", COURSES) == ("a.com/x?id", True)
    assert link_group("https://a.com/courses/red-clay/1234/x", COURSES) == (
        "a.com/courses/*/#/*",
        True,
    )
    assert link_group("https://a.com", COURSES) is None


def test_listing_links() -> None:
    body = (
        '<a href="/benefits">Benefits</a><a href="/open-classes">See all open classes</a>'
        '<a href="/courses/123">Pottery</a><a href="https://x.com/acme">X</a>'
        "<script>menu(['/courses', \"/courses\"])</script>"
    )
    assert listing_links(page(body, "https://acme.com/learn"), COURSES) == [
        "https://acme.com/open-classes",
        "https://acme.com/courses",
    ]
