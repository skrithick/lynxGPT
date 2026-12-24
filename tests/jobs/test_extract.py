"""What counts as a listing, and what must not."""

from __future__ import annotations

import json
from typing import Any

import pytest

from jobs import extract
from jobs.extract import (
    JOB_RULES,
    find_platform,
    job_postings,
    may_be_in_india,
    read_job,
    settle_years,
)
from lynxlib.listing.find import Found, best_listing
from lynxlib.listing.links import is_record_address, listing_links
from lynxlib.listing.page import Page
from lynxlib.listing.source import PageSource, Reply

URL = "https://careers.acme.com/jobs"
LONG = "You will design, build and run the services that our customers use every day. " * 10


def page(body: str, url: str = URL) -> Page:
    return Page.of(PageSource(url, f"<html><body>{body}</body></html>"))


def listing(body: str, replies: tuple[Reply, ...] = ()) -> Found | None:
    return best_listing(page(body), replies, JOB_RULES)


def card(n: int, title: str, where: str) -> str:
    return (
        f'<li class="row"><h3><a href="/jobs/{n}">{title}</a></h3>'
        f'<span class="loc">{where}</span><a href="/jobs/{n}">Apply now</a></li>'
    )


def titles(found: Found | None) -> list[str]:
    return [r["title"] for r in found.records] if found else []


# --- HTML cards ---


def test_cards_give_title_place_and_address() -> None:
    found = listing(
        "<ul>" + card(1001, "Data Engineer", "Pune, India") + card(1002, "Cook", "Paris")
    )
    assert found is not None
    assert found.records == [
        {
            "title": "Data Engineer",
            "url": "https://careers.acme.com/jobs/1001",
            "ats_id": "https://careers.acme.com/jobs/1001",
            "location": "Pune, India",
        },
        {
            "title": "Cook",
            "url": "https://careers.acme.com/jobs/1002",
            "ats_id": "https://careers.acme.com/jobs/1002",
            "location": "Paris",
        },
    ]


def test_a_link_around_a_whole_card_is_titled_by_its_heading() -> None:
    body = "".join(
        f'<a href="/job/{n}/x"><h2>Role {w}</h2><p>Chennai, India</p><p>Full-time</p></a>'
        for n, w in ((501, "One"), (502, "Two"))
    )
    found = listing(body)
    assert titles(found) == ["Role One", "Role Two"]
    assert found is not None
    assert found.records[0]["job_type"] == "Full-time"


@pytest.mark.parametrize(
    "body",
    [
        '<a href="/careers/life">Life at Acme</a><a href="/careers/benefits">Benefits</a>'
        '<a href="/careers/teams">Our teams</a><a href="/careers/students">Students</a>',
        '<a href="/blog/2026/12345-hiring">How we hire</a><a href="/news/99887">We won</a>',
        '<a href="/jobs/category/1201">Engineering</a><a href="/jobs/category/1202">Sales</a>',
        '<nav><a href="/jobs/1001">Data Engineer</a><a href="/jobs/1002">Cook</a></nav>',
        '<a href="/jobs/engineering">12 jobs</a><a href="/jobs/sales">View all jobs</a>',
        "",
    ],
)
def test_menus_articles_and_categories_are_no_jobs(body: str) -> None:
    assert listing(body) is None


# --- JSON ---


def next_data(props: Any) -> str:
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(props)}</script>'


def test_embedded_jobs_take_their_address_from_the_links_on_the_page() -> None:
    jobs: list[dict[str, Any]] = [
        {
            "data": {"jobDescription": {"websiteDescription": f"<p>{LONG}</p>"}},
            "id": 2000 + n,
            "displayName": f"Analyst {n}",
            "office": [{"name": "Hyderabad"}, {"name": "Bengaluru"}],
        }
        for n in range(6)
    ]
    hidden = [{**j, "id": j["id"] + 500, "displayName": "Secret"} for j in jobs * 3]
    links = "".join(f'<a href="/careers/analyst-{n}-{2000 + n}">Analyst {n}</a>' for n in range(4))
    found = listing(links + next_data({"internalJobs": hidden, "regularJobs": jobs}))
    assert found is not None
    assert len(found.records) == 6
    last = found.records[-1]
    assert last["url"] == "https://careers.acme.com/careers/analyst-5-2005"  # not on the page
    assert last["ats_id"] == "2005"
    assert last["location"] == "Hyderabad; Bengaluru"
    assert "every day" in last["description"]


@pytest.mark.parametrize(
    "rows",
    [
        [{"name": "Asha Rao", "title": "VP Engineering", "location": "Pune", "url": "/team/asha"}],
        [{"name": "Pune", "city": "Pune", "jobCount": 4, "url": "/jobs/pune"}],
        [{"title": "Tech day", "location": "Delhi", "date": "2026-01-01", "url": "/events/1"}],
        [{"title": "How we work", "publishedAt": "2026-01-01", "url": "/blog/how"}],
        [{"title": "Jobs", "path": "/en/jobs", "target": None}],
    ],
)
def test_people_offices_events_and_menus_are_no_jobs(rows: list[dict[str, Any]]) -> None:
    varied = [{**r, "url": f"{r.get('url')}-{n}"} for r in rows for n in range(4)]
    assert listing(next_data({"items": varied})) is None


@pytest.mark.parametrize(
    "html", ["", "<", "\x00<a href='http://[bad'>x</a>", "<?xml encoding='x'?>"]
)
def test_odd_pages_do_not_crash(html: str) -> None:
    bad = Page.of(PageSource(URL, html))
    assert find_platform(bad) is None
    assert read_job(bad, "Engineer").record == {}


def test_the_fields_of_a_job_in_json() -> None:
    row = {"jobId": 7001, "jobTitle": "Nurse", "url": "/jobs/7001", "city": "Kochi",
           "country": "India", "employmentType": ["Full-time", "Night"], "minExperience": 2,
           "maxExperience": 5, "salary": "5 LPA", "keySkills": [{"name": "Care"}, "Tact"],
           "postedDate": "2026-12-01"}  # fmt: skip
    found = listing("Nurse", (Reply("https://api.acme.com/jobs", "GET", None, {"jobs": [row]}),))
    assert found is not None
    [record] = found.records
    settle_years(record)
    assert record == {
        "title": "Nurse",
        "url": "https://careers.acme.com/jobs/7001",
        "ats_id": "7001",
        "location": "Kochi, India",
        "posted_date": "2026-12-01",
        "job_type": "Full-time, Night",
        "experience_level": "2-5 years",
        "salary_text": "5 LPA",
        "skills": ["Care", "Tact"],
    }
    least = {"min_years": "3"}
    settle_years(least)
    assert least == {"experience_level": "3+ years"}


def test_a_posting_date_beside_a_link() -> None:
    found = listing('<div><a href="/jobs/1001">Cook</a><p>Posted 3 days ago</p><p>Intern</p></div>')
    assert found is not None
    assert found.records[0]["posted_date"] == "Posted 3 days ago"
    assert found.records[0]["job_type"] == "Intern"


# --- schema.org ---


def ld(data: Any) -> str:
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def test_job_posting_fields() -> None:
    posting = {
        "@type": ["JobPosting"],
        "title": "Tester &amp; more",
        "description": f"<ul><li>{LONG}</li></ul>",
        "qualifications": "A degree in engineering, or the same knowledge gained at work.",
        "datePosted": "2026-12-01",
        "employmentType": ["FULL_TIME", "OTHER"],
        "jobLocation": [
            {"address": {"addressLocality": "Pune", "addressCountry": "IN"}},
            {"address": {"addressLocality": "Kochi", "addressCountry": {"name": "India"}}},
        ],
        "baseSalary": {
            "currency": "INR",
            "value": {"minValue": 500000, "maxValue": 700000, "unitText": "YEAR"},
        },
    }
    [record] = job_postings(page(ld({"@graph": [posting]})).doc, URL)
    assert record["title"] == "Tester & more"
    assert record["location"] == "Pune, IN; Kochi, India"
    assert record["job_type"] == "full time"
    assert record["salary_text"] == "INR 500000 - 700000 year"
    assert "<li>" in record["description"]
    assert "<h3>Qualifications</h3>" in record["description"]


# --- one job's page ---


def test_a_job_page_keeps_structure_and_drops_the_rest() -> None:
    body = (
        "<header><a href='/'>Acme</a></header><nav>Menu</nav><main><h1>Data Engineer</h1>"
        f"<p>Location: Pune</p><h2>About</h2><p>{LONG}</p><ul><li>Python</li></ul>"
        "<div class='related-jobs'><a href='/jobs/9'>Other job</a></div></main>"
        "<footer>Offices: Berlin</footer>"
    )
    job = read_job(page(body), "Data Engineer")
    text = job.record["description"]
    assert "<li>Python</li>" in text
    assert "Menu" not in text
    assert "Other job" not in text
    assert job.record["location"] == "Pune"
    assert job.in_india


def test_a_page_of_another_job_or_a_closed_one() -> None:
    other = read_job(page(f"<main><h1>Not found</h1><p>{LONG}</p></main>"), "Data Engineer")
    assert "description" not in other.record
    closed = page(f"<h1>Data Engineer</h1><p>This job is no longer available.</p><p>{LONG}</p>")
    assert read_job(closed, "Data Engineer").gone


def test_a_country_in_the_footer_does_not_place_a_job() -> None:
    body = f"<main><h1>Cook</h1><p>{LONG}</p></main><footer><p>India</p></footer>"
    assert not read_job(page(body), "Cook").in_india


# --- platforms ---


@pytest.fixture
def boards(monkeypatch: pytest.MonkeyPatch) -> None:
    def detect(url: str) -> tuple[str, dict[str, Any]] | None:
        _, found, rest = url.partition("boards.test/")
        return ("board", {"slug": rest.split("/")[0]}) if found and rest else None

    monkeypatch.setattr(extract, "detect", detect)


@pytest.mark.usefixtures("boards")
@pytest.mark.parametrize(
    ("body", "slug"),
    [
        ('<iframe src="https://boards.test/other"></iframe>', "other"),
        ('<a href="https://boards.test/acme/1">Engineer</a>', "acme"),  # named like the site
        ('<a href="https://boards.test/xyz">View open positions</a>', "xyz"),
        (
            '<a href="https://boards.test/xyz/1">A</a><a href="https://boards.test/xyz/2">B</a>',
            "xyz",
        ),
        ('<footer><a href="https://boards.test/other/1">Share</a></footer>', None),
        ("".join(f'<a href="https://boards.test/co{n}/1">C</a>' for n in range(5)), None),
    ],
)
def test_platform_links(body: str, slug: str | None) -> None:
    hit = find_platform(page(body))
    assert (hit.config["slug"] if hit else None) == slug


@pytest.mark.usefixtures("boards")
def test_platform_in_requests_and_replies() -> None:
    assert find_platform(page(""), ["https://boards.test/api"]) is not None
    rows = [{"t": "Cook", "u": f"https://boards.test/xyz/{n}"} for n in range(3)]
    assert find_platform(page(""), [Reply(URL, "GET", None, rows)]) is not None


# --- addresses ---


def test_addresses() -> None:
    assert is_record_address("https://a.com/en/jobs/12345/cook", JOB_RULES)
    assert not is_record_address("https://a.com/blog/jobs/12345", JOB_RULES)
    assert not is_record_address("https://a.com/jobs/2026", JOB_RULES)
    assert may_be_in_india("https://a.com/job/pune/cook/1")
    assert not may_be_in_india("https://a.com/job/london/cook/1")


def test_listing_links() -> None:
    body = (
        '<a href="/benefits">Benefits</a><a href="/open-roles">See all open roles</a>'
        '<a href="/jobs/123">Cook</a><a href="https://x.com/acme">X</a>'
    )
    assert listing_links(page(body, "https://acme.com/careers"), JOB_RULES) == [
        "https://acme.com/open-roles"
    ]
