from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest

from jobs.adapters import detect, workday
from jobs.adapters._board import DetailBudget, detail_budget
from jobs.http import open_http
from jobs.listing import Known
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, BlockedError, FetchError

FIX = Path(__file__).parent / "fixtures"
LIST = json.loads((FIX / "wd_nvidia_list.json").read_text("utf-8"))
DETAIL = json.loads((FIX / "wd_nvidia_detail.json").read_text("utf-8"))
BOARD = {
    "host": "nvidia.wd5.myworkdayjobs.com",
    "tenant": "nvidia",
    "site": "S",
    "country": "India",
}
INDIA = "a" * 32


def client(handler: Any) -> AsyncFetcher:
    async def nosleep(_: float) -> None: ...

    return open_http(
        JobSettings(), transport=httpx.MockTransport(handler), sleep=nosleep, intervals={}
    )


class Server:
    """A board of `jobs`, capped like Workday: totals and paging stop at 2000."""

    def __init__(self, jobs: list[Any], facets: list[Any] | None = None) -> None:
        self.jobs, self.facets = jobs, facets if facets is not None else []
        self.calls: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        if req.method == "GET":
            return httpx.Response(200, json=DETAIL)
        body = json.loads(req.content)
        jobs = self.jobs
        if "team" in body["appliedFacets"]:
            team = body["appliedFacets"]["team"][0]
            jobs = [j for j in jobs if j["team"] == team]
        jobs = jobs[:2000]
        start = body["offset"]
        reply = {"jobPostings": jobs[start : start + 20], "total": 0 if start else len(jobs)}
        return httpx.Response(200, json={**reply, "facets": [] if start else self.facets})


def many(n: int, team: str = "A", first: int = 0) -> list[dict[str, Any]]:
    return [
        {"title": f"t{i}", "externalPath": f"/job/x_R{i}", "locationsText": "Pune", "team": team}
        for i in range(first, first + n)
    ]


def facet(param: str, *values: tuple[str, str, int]) -> dict[str, Any]:
    return {
        "facetParameter": param,
        "values": [{"id": i, "descriptor": d, "count": c} for i, d, c in values],
    }


def test_match() -> None:
    host = "nvidia.wd5.myworkdayjobs.com"
    url = f"https://{host}/en-US/S/job/India/CAD_R1?source=x"
    assert detect(url) == ("workday", BOARD)
    assert detect(f"https://{host}/wday/cxs/nvidia/S/jobs") == ("workday", BOARD)
    filtered = workday.match(f"https://{host}/S?locations={INDIA}")
    assert filtered == {
        "host": host,
        "tenant": "nvidia",
        "site": "S",
        "facets": {"locations": [INDIA]},
    }
    shared = "https://wd3.myworkdaysite.com/en-US/recruiting/acme/Careers"
    assert workday.match(shared) == {
        "host": "wd3.myworkdaysite.com",
        "tenant": "acme",
        "site": "Careers",
        "country": "India",
    }


def test_india_facet() -> None:
    nested = workday.india_facets(LIST["facets"])[0]
    assert nested is not None and list(nested[0]) == ["locationHierarchy1"]
    country = facet("Location_Country", ("c", "India", 7))
    assert workday.india_facets([*LIST["facets"], country])[0] == ({"Location_Country": ["c"]}, 7)
    cities = facet("locations", ("p", "India, Pune", 2), ("q", "Indiana", 9))
    assert workday.india_facets([cities]) == [({"locations": ["p"]}, 2)]
    assert workday.india_facets([facet("x", ("i", "Indiana", 1))]) == []


async def test_record_known_and_many_places() -> None:
    jobs = [*LIST["jobPostings"][:2], {**LIST["jobPostings"][2], "locationsText": "3 Locations"}]
    srv = Server(jobs)
    first = await workday.fetch(BOARD, client(srv), frozenset())
    assert first.complete and len(first.records) == 3
    assert "<" in first.records[0]["description"] and first.records[0]["ats_id"] == "JR2014480-1"
    srv = Server(jobs)
    again = await workday.fetch(BOARD, client(srv), {r["ats_id"] for r in first.records})
    assert all("description" not in r for r in again.records)
    assert again.records[2]["location"] == first.records[2]["location"] != "3 Locations"
    assert len([c for c in srv.calls if c.method == "GET"]) == 1


async def test_capped_query_is_split() -> None:
    jobs = many(1500) + many(1000, "B", 1500)
    facets = [facet("team", ("A", "A", 1500), ("B", "B", 1000))]
    known = {f"R{i}" for i in range(2500)}
    res = await workday.fetch(BOARD, client(Server(jobs, facets)), known)
    assert res.complete and len(res.records) == 2500


async def test_a_query_to_split_is_not_paged_first() -> None:
    jobs = many(1500) + many(1000, "B", 1500)
    srv = Server(jobs, [facet("team", ("A", "A", 1500), ("B", "B", 1000))])
    await workday.fetch(BOARD, client(srv), {f"R{i}" for i in range(2500)})
    assert len(srv.calls) == 2 + 1500 // 20 + 1000 // 20


async def test_closed_jobs_do_not_stop_the_reading_of_texts() -> None:
    srv = Server(many(300))
    asked: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return srv(request)
        asked.append(request.url.path)
        return httpx.Response(403, json={"errorCode": "S22", "message": "permission denied"})

    budget = DetailBudget(math.inf)
    token = detail_budget.set(budget)
    res = await workday.fetch(BOARD, client(reply), frozenset())
    detail_budget.reset(token)
    assert len(res.records) == len(asked) == 300 and budget.refused is None


async def test_capped_without_a_facet_is_incomplete() -> None:
    known = {f"R{i}" for i in range(2500)}
    res = await workday.fetch(BOARD, client(Server(many(2500))), known)
    assert not res.complete and len(res.records) == 2000


async def test_probe() -> None:
    srv = Server([], [facet("locationCountry", (INDIA, "India", 321))])
    assert await workday.probe(BOARD, client(srv)) == 321 and len(srv.calls) == 1


async def test_errors() -> None:
    with pytest.raises(BlockedError):
        await workday.fetch(BOARD, client(lambda _: httpx.Response(403)), frozenset())
    with pytest.raises(FetchError):
        await workday.fetch(
            BOARD, client(lambda _: httpx.Response(200, json={"total": 0})), frozenset()
        )


async def test_probe_does_not_count_unclear_places_without_an_india_filter() -> None:
    places = ["2 Locations", "Indianapolis, IN", "IND - Bangalore, India"]
    srv = Server([{"title": "t", "externalPath": "/x", "locationsText": p} for p in places])
    assert await workday.probe(BOARD, client(srv)) == 1
    assert json.loads(srv.calls[-1].content)["searchText"] == "India"


async def test_a_bare_salem_does_not_make_a_board_indian() -> None:
    salem = facet("locations", (INDIA, "Winston-Salem", 3), ("b" * 32, "SALEM RDC - 5639", 1))
    srv = Server([{"title": "t", "externalPath": "/x", "locationsText": "SALEM RDC - 5639"}])
    srv.facets = [salem]
    assert await workday.probe(BOARD, client(srv)) == 0


async def test_the_job_page_settles_the_country(monkeypatch: pytest.MonkeyPatch) -> None:
    info = {**DETAIL["jobPostingInfo"], "location": "SALEM RDC - 5639"}
    info["country"] = {"descriptor": "United States of America"}
    monkeypatch.setitem(DETAIL, "jobPostingInfo", info)
    srv = Server([{"title": "t", "externalPath": "/x_R1", "locationsText": "SALEM RDC - 5639"}])
    res = await workday.fetch(BOARD, client(srv), frozenset())
    assert res.records[0]["location"] == "SALEM RDC - 5639, United States of America"


# "TN" and "IN" also are Tennessee and Indiana.
@pytest.mark.parametrize("place", ["DLF CYBERCITY 12B", "Ennore, TN", "MARKSQUARE, Bengaluru, IN"])
@pytest.mark.parametrize("known", [frozenset(), frozenset({"R1"})])
async def test_an_office_name_under_the_india_filter_is_in_india(
    known: frozenset[str], place: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = {**DETAIL["jobPostingInfo"], "location": place}
    monkeypatch.setitem(DETAIL, "jobPostingInfo", info)
    jobs = [{"title": "t", "externalPath": "/x_R1", "locationsText": place}]
    srv = Server(jobs, [facet("locationCountry", (INDIA, "India", 1))])
    res = await workday.fetch(BOARD, client(srv), known)
    assert res.records[0]["location"] == f"{place}, India"


async def test_a_filter_that_finds_nothing_gives_way_to_the_next() -> None:
    """Baker Hughes: one location facet counts 70 jobs and returns none, another works."""
    broken = facet("locationHierarchy1", ("dead", "Bangalore", 70))
    works = facet("locationHierarchy", ("live", "Bangalore", 19))

    def server(alive: str) -> Any:
        def reply(req: httpx.Request) -> httpx.Response:
            if req.method == "GET":
                return httpx.Response(200, json=DETAIL)
            applied = json.loads(req.content)["appliedFacets"]
            jobs = many(3) if not applied or [alive] in applied.values() else []
            body = {"jobPostings": jobs, "total": len(jobs), "facets": [broken, works]}
            return httpx.Response(200, json=body)

        return reply

    res = await workday.fetch(BOARD, client(server("live")), frozenset())
    assert len(res.records) == 3
    with pytest.raises(FetchError, match="counted, none sent"):  # not an empty board
        await workday.fetch(BOARD, client(server("nobody")), frozenset())


async def test_the_cities_of_a_known_job_come_from_the_store() -> None:
    jobs = [{"title": "t", "externalPath": "/x_R1", "locationsText": "2 Locations"}]
    srv = Server(jobs, [facet("locationCountry", (INDIA, "India", 1))])
    known = Known({"R1"}, {"R1": "Pune, India; Mumbai, India"})
    res = await workday.fetch(BOARD, client(srv), known)
    assert res.records[0]["location"] == "Pune, India; Mumbai, India"
    assert all(c.method == "POST" for c in srv.calls)  # its page was not opened
