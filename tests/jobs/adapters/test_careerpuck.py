from __future__ import annotations

from typing import Any

import httpx

from jobs.adapters import careerpuck
from jobs.http import open_http
from jobs.settings import JobSettings


def job(aid: str, location: str) -> dict[str, Any]:
    return {
        "permalink": aid,
        "status": "public",
        "title": "Account Development Representative",
        "content": "&lt;h3&gt;What You&amp;apos&semi;ll Do&lt;&sol;h3&gt;",
        "location": location,
        "offices": [{"name": location}],
        "salaryDescription": "₹1,642,400 - ₹2,792,000 / year",
        "postedAt": "2026-12-14T18:39:42.544Z",
        "publicUrl": f"https://app.careerpuck.com/job-board/avalara/job/{aid}",
    }


async def test_board() -> None:
    reply = {
        "jobs": [job("a", "Pune, India"), job("b", "Durham, North Carolina"), {}],
        "employerProfile": {"name": "Avalara"},
    }
    http = open_http(
        JobSettings(_env_file=None),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply)),
    )
    config = careerpuck.match("https://app.careerpuck.com/job-board/avalara/job/1")
    assert config == {"slug": "avalara"}
    (rec,) = (await careerpuck.fetch(config, http, set())).records
    assert rec["location"] == "Pune, India" and rec["company"] == "Avalara"
    assert rec["description"] == "<h3>What You&apos;ll Do</h3>"
    assert rec["salary_text"].startswith("₹")
    assert await careerpuck.probe(config, http) == 1
