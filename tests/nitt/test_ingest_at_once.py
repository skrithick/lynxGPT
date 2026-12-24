"""Handling several items at the same time: what is stored must not depend on it.

Two items at once need two connections, so this uses a new database on a private server.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from ingest_fakes import World, page, paragraph, scan_pdf, text_pdf
from sqlalchemy import text
from test_models import upgrade

from lynxlib.core.errors import LLMCallError, LLMQuotaError
from lynxlib.db import Database
from lynxlib.db.settings import DbSettings
from lynxlib.documents import Converter
from lynxlib.llm.types import EmbedTask, Usage
from nitt.answers import NEWEST_NOTICES
from nitt.app import Nitt
from nitt.ingest import IngestSummary, SiteIngestSummary, ingest_notices, ingest_site
from nitt.models import Notice, SitePage
from nitt.settings import NittSettings

TABLES = {
    "notice": "id",
    "noticeversion": "id",
    "sitepage": "id",
    "chunk": "source, item_id, chunk_index",
}


class SlowWorld(World):
    """Model and conversion calls take a moment, each a different one, so that items finish out
    of order. It counts how many run at the same time."""

    def __init__(self, db: Database, tmp_path: Path) -> None:
        super().__init__(db, tmp_path)
        self.random = random.Random(7)
        self.busy = self.most_busy = 0
        self.started = asyncio.Event()
        self.hold: Callable[[str], float] = lambda text: self.random.uniform(0, 0.02)
        embed = self.llm._embed_batch

        async def slow_embed(texts: list[str], task: EmbedTask) -> tuple[list[list[float]], Usage]:
            await self._wait(texts[0])
            return await embed(texts, task)

        self.llm._embed_batch = slow_embed  # type: ignore[method-assign]

    async def _wait(self, what: str) -> None:
        self.busy += 1
        self.started.set()
        self.most_busy = max(self.most_busy, self.busy)
        try:
            await asyncio.sleep(self.hold(what))
        finally:
            self.busy -= 1

    def nitt(self) -> Nitt:
        nitt = super().nitt()

        async def firecrawl(request: httpx.Request) -> httpx.Response:
            reply = self._firecrawl(request)
            await self._wait(json.loads(request.content)["url"])
            return reply

        nitt._converter = lambda: Converter(
            nitt.deps.settings, transport=httpx.MockTransport(firecrawl)
        )
        return nitt


@pytest.fixture
async def pooled(fresh_url: str) -> AsyncIterator[Database]:
    await asyncio.wait_for(upgrade(fresh_url), 120)
    database = Database.from_settings(DbSettings(_env_file=None), url=fresh_url)
    yield database
    await database.dispose()


@pytest.fixture
def world(pooled: Database, tmp_path: Path) -> SlowWorld:
    world = SlowWorld(pooled, tmp_path)
    world.at_once = 4
    return world


async def dump(world: World) -> dict[str, list[tuple[Any, ...]]]:
    async with world.db.read() as s:
        return {
            table: [tuple(r) for r in await s.execute(text(f"SELECT * FROM {table} ORDER BY {by}"))]
            for table, by in TABLES.items()
        }


async def clear(world: World) -> None:
    async with world.db.session() as s, s.begin():
        await s.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY"))


def fill(world: World, edition: str) -> None:
    """Notices and pages of every kind, some of them bad, some sharing a scan."""
    put = world.site.put
    links = []
    for n in range(8):
        links.append(put(f"/n/{n}", page(paragraph(f"{edition} topic {n}"), f"Notice {n}")))
    links.append(put("/n/scan.pdf", scan_pdf("shared")))
    links.append(put("/n/same.pdf", scan_pdf("shared")))
    links.append(put("/n/refused.pdf", scan_pdf("refused")))
    links.append(put("/n/gone", "gone", status=404))
    links.append(put("/n/text.pdf", text_pdf(f"{edition} rules")))
    put("/f/a.pdf", scan_pdf("attached"))
    body = paragraph(f"{edition} forms") + "<a href='/f/a.pdf'>A</a><a href='/n/scan.pdf'>S</a>"
    links.append(put("/n/files", page(body, "Forms")))
    world.ocr_status[links[10]] = 400
    world.site.notices(*links)
    pages = [put(f"/p/{n}", page(paragraph(f"{edition} page {n}"), f"Page {n}")) for n in range(9)]
    world.map(*pages, put("/p/thin", page("<p>Loading</p>")), links[8])


async def everything(world: World) -> tuple[Any, ...]:
    """Two editions of the site, taken in; all that is left behind by it."""
    await clear(world)
    done: list[Any] = []
    for edition in ("first", "second", "second"):
        fill(world, edition)
        done.append(await ingest_notices(world.nitt()))
        done.append(await ingest_site(world.nitt()))
    latest = await world.nitt().corpus.leading("notices", order_by=NEWEST_NOTICES, limit=8)
    return done, await dump(world), latest, world.bucket.objects, sorted(world.converted)


async def test_what_is_stored_is_the_same_as_one_at_a_time(
    pooled: Database, tmp_path: Path
) -> None:
    alone, together = SlowWorld(pooled, tmp_path), SlowWorld(pooled, tmp_path)
    together.at_once = 4
    expected = await everything(alone)
    assert await everything(together) == expected
    assert (alone.most_busy, together.most_busy >= 3) == (1, True)
    summaries, rows, *_ = expected
    assert summaries[0] == IngestSummary(new=13, changed=0, unchanged=0, failed=1)
    assert summaries[1] == SiteIngestSummary(scraped=11, unchanged=0, skipped=0, failed=0)
    assert len(rows["chunk"]) >= 24


async def test_items_that_share_a_scan_pay_for_it_once(world: SlowWorld) -> None:
    urls = [world.site.put(f"/n/{n}.pdf", scan_pdf("shared")) for n in range(4)]
    world.site.notices(*urls)
    assert (await ingest_notices(world.nitt())).new == 4
    assert len(world.ocr) == 1


async def test_max_new_pays_for_no_page_too_many(world: SlowWorld) -> None:
    world.map(*(world.site.put(f"/p/{n}.pdf", scan_pdf(f"scan {n}")) for n in range(9)))
    assert (await ingest_site(world.nitt(), max_new=5)).scraped == 5
    assert (len(world.ocr), len(await world.rows(SitePage))) == (5, 5)


async def test_a_page_that_is_listed_twice_is_stored_once(world: SlowWorld) -> None:
    urls = [world.site.put(f"/p/{n}", page(paragraph(f"page {n}"))) for n in range(3)]
    world.map(urls[0], urls[0], urls[1], urls[2], urls[1])
    summary = await ingest_site(world.nitt())
    assert (summary.scraped, summary.unchanged, summary.failed) == (3, 2, 0)


async def test_a_page_that_fails_leaves_its_place_to_another(world: SlowWorld) -> None:
    urls = [world.site.put(f"/p/{n}", page(paragraph(f"page {n}"))) for n in range(6)]
    world.site.put(urls[1], "gone", status=404)
    world.map(*urls)
    summary = await ingest_site(world.nitt(), max_new=4)
    assert (summary.scraped, summary.failed) == (4, 1)
    assert [p.url for p in await world.rows(SitePage)] == [urls[n] for n in (0, 2, 3, 4)]


async def test_a_stopped_run_keeps_every_conversion_it_asked_for(world: SlowWorld) -> None:
    urls = [world.site.put(f"/n/{n}.pdf", scan_pdf(f"scan {n}")) for n in range(20)]
    world.site.notices(*urls)
    # The third fails while the conversion after it is still running.
    world.hold = lambda what: 0.3 if what == urls[3] else 0.0
    world.llm.fail, world.llm.fail_on = LLMQuotaError("used up"), urls[2]

    with pytest.raises(LLMQuotaError):
        await ingest_notices(world.nitt())

    assert [n.canonical_url for n in await world.rows(Notice)] == urls[:2]
    asked = len(world.ocr)
    assert urls[3] in world.converted and asked <= 6
    world.llm.fail = None
    assert (await ingest_notices(world.nitt())).new == 18
    assert len(world.ocr) == 20  # none of them twice


async def test_a_cancelled_run_ends_at_once(world: SlowWorld) -> None:
    urls = [world.site.put(f"/n/{n}.pdf", scan_pdf(f"scan {n}")) for n in range(8)]
    world.site.notices(*urls)
    world.hold = lambda what: 60.0
    task = asyncio.create_task(ingest_notices(world.nitt()))
    await asyncio.wait_for(world.started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert world.busy == 0


async def test_five_model_failures_in_a_row_end_the_run(world: SlowWorld) -> None:
    urls = [world.site.put(f"/n/{n}", page(paragraph(f"topic {n}"))) for n in range(40)]
    world.site.notices(*urls)
    world.llm.fail = LLMCallError("unfamiliar words")
    with pytest.raises(LLMCallError, match="unfamiliar"):
        await ingest_notices(world.nitt())
    assert len(world.site.asked) < 41
    assert await world.rows(Notice) == []


def test_four_items_are_handled_at_once_unless_set_otherwise() -> None:
    assert NittSettings.model_fields["nitt_ingest_at_once"].default == 4
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        NittSettings(nitt_ingest_at_once=0)
