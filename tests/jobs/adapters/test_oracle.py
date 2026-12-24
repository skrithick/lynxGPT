from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from jobs.adapters import detect, oracle
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.documents import to_blocks
from lynxlib.fetch import AsyncFetcher, FetchError

FIX = Path(__file__).parent / "fixtures"
LIST = json.loads((FIX / "oracle_hcbt_list.json").read_text("utf-8"))
DETAIL = json.loads((FIX / "oracle_hcbt_detail.json").read_text("utf-8"))
BOARD = {"host": "hcbt.fa.em2.oraclecloud.com", "site": "CX"}
REQS = LIST["items"][0]["requisitionList"]
FIRST = str(REQS[0]["Id"])


class Server:
    def __init__(self, reqs: list[Any], detail: Any = DETAIL, total: int | None = None) -> None:
        self.reqs, self.detail = reqs, detail
        self.total = len(reqs) if total is None else total
        self.site_name = "Candidate Experience site"
        self.queries: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "RequisitionDetails" in url:
            return httpx.Response(200, json=self.detail)
        if "/hcmUI/" in url:
            return httpx.Response(
                200, text=f'<meta property="og:site_name" content="{self.site_name}"/>'
            )
        self.queries.append(url)
        offset = int(re.search(r"offset=(\d+)", url)[1])  # type: ignore[index]
        limit = int(re.search(r"limit=(\d+)", url)[1])  # type: ignore[index]
        item = {
            "requisitionList": self.reqs[offset : offset + limit],
            "TotalJobsCount": self.total,
            "organizationsFacet": [{"Name": "Kotak Mahindra Bank Ltd", "TotalCount": self.total}],
        }
        return httpx.Response(200, json={"items": [item]})

    def client(self) -> AsyncFetcher:
        async def nosleep(_: float) -> None: ...

        return open_http(JobSettings(), transport=httpx.MockTransport(self), sleep=nosleep)


def many(n: int) -> list[dict[str, Any]]:
    return [{"Id": str(i), "Title": f"t{i}", "PrimaryLocation": "India"} for i in range(n)]


def test_match() -> None:
    url = f"https://{BOARD['host']}/hcmUI/CandidateExperience/en/sites/CX/job/1"
    assert detect(url) == ("oracle", BOARD)
    assert oracle.match("https://x.oraclecloud.com/") is None


async def test_record() -> None:
    res = await oracle.fetch(BOARD, Server(REQS).client(), frozenset())
    assert res.complete and len(res.records) == len(REQS)
    rec = res.records[0]
    assert rec["ats_id"] == FIRST and rec["company"] == "Kotak Mahindra Bank Ltd"
    assert rec["url"].endswith(f"/sites/CX/job/{FIRST}")
    assert "## Job details" in (to_blocks(rec["description"]) or "")


async def test_site_name_job_url_and_known() -> None:
    srv = Server(REQS)
    srv.site_name = "Careers at Marriott"
    board = {**BOARD, "job_url": "https://careers.x.com/job/{Id}"}
    res = await oracle.fetch(board, srv.client(), {FIRST})
    rec = res.records[0]
    assert rec["company"] == "Marriott" and rec["url"] == f"https://careers.x.com/job/{FIRST}"
    assert "description" not in rec


async def test_blurb_is_not_a_description_but_short_text_is() -> None:
    blurb = {"items": [{"CorporateDescriptionStr": "<p>We are great</p>", "Category": "Nursing"}]}
    res = await oracle.fetch(BOARD, Server(many(1), blurb).client(), frozenset())
    assert res.records[0]["description"] == ""
    reqs = [{**many(1)[0], "ShortDescriptionStr": "Ward nurse"}]
    res = await oracle.fetch(BOARD, Server(reqs, blurb).client(), frozenset())
    assert res.records[0]["description"].startswith("Ward nurse")


async def test_past_the_cap_the_query_is_split_by_age() -> None:
    srv = Server(many(10_000), total=13_000)
    res = await oracle.fetch(BOARD, srv.client(), {str(i) for i in range(10_000)})
    assert len(res.records) == 10_000 and not res.complete  # each half is over the cap here
    assert any("selectedPostingDatesFacet=31," in q for q in srv.queries)
    assert max(int(q.rsplit("=", 1)[1]) for q in srv.queries) < 10_000


async def test_probe_and_wrong_shape() -> None:
    assert await oracle.probe(BOARD, Server(many(3)).client()) == 3
    client = open_http(
        JobSettings(),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"items": []})),
    )
    with pytest.raises(FetchError):
        await oracle.fetch(BOARD, client, frozenset())
