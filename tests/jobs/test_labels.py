"""Short texts of jobs read by a scripted model, each wording once."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import insert, select, update

from jobs.labels import KINDS, label_new, place_text, posted_on, read_reply
from jobs.models import Job, JobLabel, JobText
from jobs.titles import level_said
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import LLMCallError, LLMQuotaError
from lynxlib.db import Database
from lynxlib.llm import LLMResponse, Usage
from lynxlib.llm.fake import FakeCall, FakeLLM
from lynxlib.registry.models import Site

NOW = datetime(2026, 12, 23, tzinfo=UTC)
TODAY = NOW.date()
KIND = {k.name: k for k in KINDS}


def read(kind: str, raw: str, **entry: Any) -> dict[str, Any] | None:
    reply = json.dumps({"items": [{"n": 1, **entry}]})
    return read_reply(KIND[kind], reply, [raw], TODAY).get(raw)


@pytest.mark.parametrize(
    ("entry", "answer"),
    [
        ({"k": "ago", "days": 30, "more": True}, {"days": 30, "more": True}),
        ({"k": "ago", "days": 0, "more": False}, {"days": 0}),
        ({"k": "ago", "days": -1}, None),
        ({"k": "ago", "days": "3"}, None),
        ({"k": "date", "date": "2026-12-20"}, {"date": "2026-12-20"}),
        ({"k": "date", "date": "2027-01-31"}, {}),  # a last date to apply
        ({"k": "date", "date": "31/12/2026"}, None),
        ({"k": "none"}, {}),
        ({"k": "maybe"}, None),
    ],
)
def test_when_a_job_was_posted(entry: dict[str, Any], answer: dict[str, Any] | None) -> None:
    assert read("posted", "x", **entry) == answer


def test_a_day_counts_back_from_when_the_job_was_first_seen() -> None:
    seen = date(2026, 12, 20)
    assert posted_on({"days": 30, "more": True}, seen) == (date(2026, 11, 20), True)
    assert posted_on({"date": "2026-12-01"}, seen) == (date(2026, 12, 1), False)
    assert posted_on({}, seen) == (None, False)


def test_places_have_one_spelling_and_a_real_state() -> None:
    pune = {"c": "Pune", "s": "Maharashtra"}
    given = [{"c": "Bangalore", "s": "Karnataka"}, pune, pune, {"c": "Paris", "s": "France"}]
    answer = read("location", "x", p=given)
    assert answer == {"places": [["Bengaluru", "Karnataka"], ["Pune", "Maharashtra"]]}
    assert read("location", "x", p=[]) == {"places": []}
    assert read("location", "x", p=[{"c": "Paris", "s": "France"}]) is None
    assert place_text([["Pune", "Maharashtra"], ["Delhi", "Delhi"], ["", "Goa"]]) == (
        "Pune, Maharashtra; Delhi; Goa"
    )
    assert place_text([]) == "India"


def test_a_title_is_only_cut_and_a_company_stays_itself() -> None:
    raw = "Acquisition Manager_Sales_0412"
    answer = {"title": "Acquisition Manager", "level": None}
    assert read("title", raw, t="Acquisition Manager", v="none") == answer
    assert read("title", raw, t="Sales Lead", v="Lead or principal") is None
    assert read("company", "ACME PVT LTD", c="Acme") == {"name": "Acme"}
    assert read("company", "ACME PVT LTD", c="Globex") is None


@pytest.mark.parametrize(
    ("title", "level", "kept"),
    [
        ("Sr. Officer - Production", "Senior", True),
        ("Azure DevOps Engineer", "Senior", False),  # the model took it from the years
        ("Shift_Lead_3", "Lead or principal", True),
        ("International Sales", "Internship", False),
        ("AVP - Audit", "Vice president", True),
        ("Cook", "boss", False),
        ("Cook", ["Senior"], False),
    ],
)
def test_a_level_has_its_word_in_the_title(title: str, level: object, kept: bool) -> None:
    assert level_said(level, title) == (level if kept else None)


class Model(FakeLLM):
    """Reads "City <n>" as a place, unless `fail` says otherwise."""

    def __init__(self, bad: str = "", error: Exception | None = None) -> None:
        super().__init__()
        self.bad, self.error = bad, error

    async def _generate(self, messages: Any, **kw: Any) -> LLMResponse:
        self.push(self._reply)
        return await super()._generate(messages, **kw)

    def _reply(self, call: FakeCall) -> LLMResponse:
        if self.error:
            raise self.error
        lines = re.findall(r"^(\d+) \| (.*)$", call.messages[1].content, re.M)
        entries = [
            {"n": int(n), "p": "?" if raw == self.bad else [{"c": raw, "s": "Goa"}]}
            for n, raw in lines
        ]
        return LLMResponse(text=json.dumps({"items": entries}), usage=Usage(100, 10))


async def add(db: Database, *jobs: dict[str, Any]) -> None:
    async with db.session() as s, s.begin():
        await s.execute(insert(Site).values(id=1, slug="acme", name="Acme", url="https://a.in"))
        for n, over in enumerate(jobs):
            if hash_ := over.get("text_hash"):
                known = await s.scalar(select(JobText.hash).where(JobText.hash == hash_))
                if known is None:
                    await s.execute(insert(JobText).values(hash=hash_, body="Work."))
            row = {
                "id": str(n), "site_id": 1, "title": "Cook", "company": "Acme",
                "url": f"https://a.in/{n}", "content_hash": "x", "first_seen_at": NOW,
                "last_seen_at": NOW, "updated_at": NOW, **over,
            }  # fmt: skip
            await s.execute(insert(Job).values(**row))


async def answers(db: Database) -> dict[str, Any]:
    async with db.read() as s:
        return {r.raw: r.answer for r in (await s.execute(select(JobLabel))).scalars()}


async def run(db: Database, llm: Model, kind: str = "location") -> Any:
    return await label_new(db, llm, FixedClock(NOW), parallel=1, kinds=[KIND[kind]])


async def test_each_wording_is_asked_for_once(db: Database) -> None:
    await add(db, *({"location": f"City {n % 70}"} for n in range(90)), {"location": None})
    llm = Model(bad="City 3")
    result = await run(db, llm)
    # 60 and 10, then the one without a usable answer once more on its own
    assert (result.calls, result.done, result.unread) == (3, {"location": 69}, 1)
    found = await answers(db)
    assert len(found) == 70
    assert (found["City 1"], found["City 3"]) == ({"places": [["City 1", "Goa"]]}, {})
    assert (await run(db, llm)).calls == 0


async def test_out_of_quota_stops_and_the_next_run_goes_on(db: Database) -> None:
    await add(db, {"location": "City 1"})
    assert (await run(db, Model(error=LLMQuotaError("out")))).stopped_by == "llm_quota"
    failed = await run(db, Model(error=LLMCallError("agent failed (server): 500")))
    assert (failed.stopped_by, await answers(db)) == (None, {})
    assert (await run(db, Model())).done == {"location": 1}


async def test_every_title_of_a_listed_job_is_asked_for_once(db: Database) -> None:
    await add(
        db,
        {"title": "No text"},
        {"title": "Own text", "text_hash": "a"},
        {"title": "Own text", "text_hash": "b"},
        {"title": "Gone"},
    )
    async with db.session() as s, s.begin():
        gone = {"is_active": False, "removed_at": NOW - timedelta(days=1)}
        await s.execute(update(Job).where(Job.title == "Gone").values(**gone))
    llm = Model()
    await run(db, llm, "title")
    sent = re.findall(r"\| (.*)", llm.calls[0].messages[1].content)
    assert sorted(sent) == ["No text", "Own text"]
