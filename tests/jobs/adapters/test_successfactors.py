from __future__ import annotations

import httpx
import pytest

from jobs.adapters import successfactors
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError


def item(jid: str, title: str, location: str) -> str:
    return (
        f"<item><title>{title} ({location})</title><link>https://careers.acme.com/job/{jid}/</link>"
        f"<g:id>{jid}</g:id><g:location>{location}</g:location>"
        "<description><![CDATA[&lt;p&gt;Build R&amp;amp;D&lt;/p&gt;]]></description></item>"
    )


ITEMS = (
    item("1", "ENGINEER L1(CONTRACT)", "Chennai, IND-33, IN, 600119"),
    item("2", "Developer", "IN"),
    item("3", "Developer", "Cebu, PHL-CE, PH, 6000"),
    item("4", "Analyst", "Indianapolis, IN, US"),
    item("5", "Clerk", "Mumbai"),
    "<item><title>No id</title></item>",
)
FEED = f'<rss xmlns:g="http://base.google.com/ns/1.0"><channel>{"".join(ITEMS)}</channel></rss>'


def client(body: str) -> AsyncFetcher:
    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://careers.acme.com/sitemal.xml"
        return httpx.Response(200, text=body)

    return open_http(JobSettings(_env_file=None), transport=httpx.MockTransport(handler))


async def test_the_feed() -> None:
    listing = await successfactors.fetch({"host": "careers.acme.com"}, client(FEED), {"2"})
    first, second, third = listing.records
    assert first == {
        "ats_id": "1",
        "title": "ENGINEER L1(CONTRACT) ",
        "url": "https://careers.acme.com/job/1/",
        "location": "Chennai, India",
        "description": "<p>Build R&amp;D</p>",
    }
    assert (second["location"], "description" in second) == ("India", False)
    assert third["location"] == "Mumbai"
    assert listing.complete


async def test_a_feed_cut_short_removes_no_job() -> None:
    with pytest.raises(FetchError, match="not a job listing"):
        await successfactors.fetch({"host": "careers.acme.com"}, client(FEED[:-20]), set())
