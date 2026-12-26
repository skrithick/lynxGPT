"""The updates of the app's data: one at a time, each one whole."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Awaitable, Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import fakeredis
import pytest
from botocore.exceptions import ClientError
from ingest_fakes import Bucket, World, page, paragraph
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from lynxlib.cache import Cache
from lynxlib.core.errors import (
    Conflict,
    LLMDisabledError,
    LLMQuotaError,
    LynxError,
    UsageError,
)
from lynxlib.crawl import CrawlError, CrawlResult, CrawlRules, read_sitemap
from lynxlib.db import Database
from lynxlib.retrieval import Answerer, AnswerPrompt
from lynxlib.retrieval.models import Chunk
from lynxlib.storage import FileStore
from nitt import operations
from nitt.app import Nitt
from nitt.ingest import IngestSummary, SiteIngestSummary
from nitt.models import Notice, NoticeVersion, SitePage

TABLES = (Chunk, NoticeVersion, Notice, SitePage)


class Files(Bucket):
    """The ingestion tests' bucket, which can also list and delete."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.refused: set[str] = set()

    def get_paginator(self, name: str) -> Files:
        return self

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict[str, Any]]:
        if self.down:
            error = {"Error": {"Code": "AccessDenied", "Message": "PROVIDER-WORDS key AKIA1"}}
            raise ClientError(error, "ListObjectsV2")
        return [{"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}]

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        if Key in self.refused:
            error = {"Error": {"Code": "AccessDenied", "Message": "PROVIDER-WORDS"}}
            raise ClientError(error, "DeleteObject")
        del self.objects[Key]


@pytest.fixture
def world(db: Database, tmp_path: Path) -> World:
    world = World(db, tmp_path)
    world.bucket = Files()
    return world


async def fill(world: World) -> Nitt:
    """One notice and one page, stored as a real run stores them, and a sitemap."""
    notice = world.site.put("/n/exam", page(paragraph("the examinations"), "Exams"))
    world.site.notices(notice)
    hostel = world.site.put("/home/hostel/", page(paragraph("the hostels"), "Hostels"))
    world.map(hostel)
    nitt = world.nitt()
    await operations.update_site(nitt)
    await operations.update_notices(nitt)
    world.bucket.objects["converted/abc.md"] = b"paid for"
    world.bucket.objects["elsewhere/x"] = b"not the app's"
    return nitt


async def counts(world: World) -> list[int]:
    return [len(await world.rows(model)) for model in TABLES]


class Crawls:
    """Stands in for `crawl_site`, noting what it was asked."""

    def __init__(self) -> None:
        self.asked: list[tuple[int | None, int]] = []
        self.fail: Exception | None = None
        self.before: Callable[[], Awaitable[None]] | None = None

    async def __call__(
        self,
        rules: CrawlRules,
        settings: Any,
        sitemap_path: Path,
        *,
        max_pages: int | None = None,
        max_new_pages: int = 0,
    ) -> CrawlResult:
        self.asked.append((max_pages, max_new_pages))
        if self.before:
            await self.before()
        if self.fail:
            raise self.fail
        pages = read_sitemap(sitemap_path)
        return CrawlResult(pages=pages, new=0)


@pytest.fixture
def crawls(monkeypatch: pytest.MonkeyPatch) -> Crawls:
    fake = Crawls()
    monkeypatch.setattr(operations, "crawl_site", fake)
    return fake


# --- one at a time ------------------------------------------------------------------------

OPERATIONS = ("crawl", "update_notices", "update_site", "refresh", "flush", "reembed")


@pytest.mark.parametrize("name", OPERATIONS)
async def test_a_second_operation_is_refused_before_it_does_anything(
    world: World, crawls: Crawls, name: str
) -> None:
    nitt = await fill(world)
    before = (await counts(world), dict(world.bucket.objects), world.sitemap.read_bytes())
    asked, calls, version = len(world.site.asked), len(world.llm.calls), await nitt.corpus.version()

    async with world.db.exclusive("NITT update"):
        with pytest.raises(Conflict, match="NITT update is already running"):
            await getattr(operations, name)(nitt)

    assert (await counts(world), world.bucket.objects, world.sitemap.read_bytes()) == before
    assert (len(world.site.asked), len(world.llm.calls), crawls.asked) == (asked, calls, [])
    assert await nitt.corpus.version() == version


@contextlib.asynccontextmanager
async def ingesting(world: World, nitt: Nitt) -> Any:
    """An ingestion of one new page that waits, holding the lock, until the block ends."""
    world.map(world.site.put("/home/new/", page(paragraph("a new thing"), "New")))
    reached, go = asyncio.Event(), asyncio.Event()
    embed = world.llm._embed_batch

    async def wait(texts: list[str], task: Any) -> Any:
        reached.set()
        await go.wait()
        return await embed(texts, task)

    world.llm._embed_batch = wait  # type: ignore[method-assign]
    task = asyncio.create_task(operations.update_site(nitt))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        yield task
    finally:
        go.set()
        world.llm._embed_batch = embed  # type: ignore[method-assign]
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_a_flush_while_ingesting_is_refused(world: World) -> None:
    nitt = await fill(world)
    async with ingesting(world, nitt) as task:
        with pytest.raises(Conflict):
            await operations.flush(nitt)
        assert (await counts(world))[3] == 1
    assert task.result().scraped == 1
    assert (await counts(world))[3] == 2  # and the ingestion was not disturbed


async def test_an_interrupted_run_lets_go_of_the_lock_and_leaves_whole_items(world: World) -> None:
    nitt = await fill(world)
    before = await counts(world)
    async with ingesting(world, nitt) as task:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await counts(world) == before  # no row without its chunks
    await operations.flush(nitt)


@pytest.mark.parametrize("limit", [0, -1])
@pytest.mark.parametrize(
    ("name", "argument"),
    [("crawl", "max_pages"), ("refresh", "max_pages"), ("update_site", "max_new")],
)
async def test_a_limit_below_1_is_refused_before_the_lock(
    world: World, crawls: Crawls, name: str, argument: str, limit: int
) -> None:
    world.map()
    async with world.db.exclusive("NITT update"):  # so a later check would say Conflict
        with pytest.raises(UsageError, match=argument):
            await getattr(operations, name)(world.nitt(), **{argument: limit})
    assert (crawls.asked, world.site.asked) == ([], [])


# --- crawl and refresh --------------------------------------------------------------------


async def test_max_pages_limits_the_new_pages_and_lifts_the_page_cap(
    world: World, crawls: Crawls
) -> None:
    world.map("https://www.nitt.edu/home/a/", "https://www.nitt.edu/home/b/")
    nitt = world.nitt()

    assert (await operations.crawl(nitt)).pages_found == 2
    await operations.crawl(nitt, max_pages=7)

    assert crawls.asked == [(None, 0), (0, 7)]


async def test_update_site_stores_no_more_than_max_new(world: World) -> None:
    urls = [
        world.site.put(f"/home/{n}/", page(paragraph(f"subject {n}"), n)) for n in ("a", "b", "c")
    ]
    world.map(*urls)

    assert (await operations.update_site(world.nitt(), max_new=2)).scraped == 2
    assert len(await world.rows(SitePage)) == 2


async def test_redo_scans_is_passed_on(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, Any]] = []

    async def pages(nitt: Nitt, **kw: Any) -> SiteIngestSummary:
        seen.append(("pages", kw))
        return SiteIngestSummary(scraped=1, unchanged=0, skipped=0, failed=0)

    async def notices(nitt: Nitt, **kw: Any) -> IngestSummary:
        seen.append(("notices", kw))
        return IngestSummary(new=2, changed=0, unchanged=0, failed=0)

    async def crawl_site(*args: Any, **kw: Any) -> CrawlResult:
        seen.append(("crawl", kw))
        return CrawlResult(pages=[], new=0)

    monkeypatch.setattr(operations, "ingest_site", pages)
    monkeypatch.setattr(operations, "ingest_notices", notices)
    monkeypatch.setattr(operations, "crawl_site", crawl_site)
    nitt = world.nitt()

    await operations.update_site(nitt, max_new=4, redo_scans=True)
    await operations.update_notices(nitt, redo_scans=True)
    done = await operations.refresh(nitt, max_pages=3, redo_scans=True)

    assert seen == [
        ("pages", {"max_new": 4, "redo_scans": True}),
        ("notices", {"redo_scans": True}),
        ("crawl", {"max_pages": 0, "max_new_pages": 3}),
        ("pages", {"max_new": 3, "redo_scans": True}),
        ("notices", {"redo_scans": True}),
    ]
    assert (done.crawl.pages_found, done.pages.scraped, done.notices.new) == (0, 1, 2)


async def test_refresh_holds_one_lock_over_all_its_steps(world: World, crawls: Crawls) -> None:
    notice = world.site.put("/n/exam", page(paragraph("the examinations"), "Exams"))
    world.site.notices(notice)
    world.map(world.site.put("/home/hostel/", page(paragraph("the hostels"), "Hostels")))
    refused: list[str] = []

    async def try_the_lock() -> None:
        with pytest.raises(Conflict):
            async with world.db.exclusive("NITT update"):
                pass
        refused.append("held")

    crawls.before = try_the_lock
    done = await operations.refresh(world.nitt())

    assert refused == ["held"]
    assert (done.pages.scraped, done.notices.new) == (1, 1)


async def test_refresh_stops_at_the_first_step_that_raises(world: World, crawls: Crawls) -> None:
    world.map()
    crawls.fail = CrawlError("Not one page was fetched")

    with pytest.raises(CrawlError):
        await operations.refresh(world.nitt())

    assert (world.site.asked, world.llm.calls) == ([], [])


# --- a real crawl, in its child process, of a loopback site --------------------------------


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """Path to HTML; anything else is a server error. The app's rules are pointed at it."""
    pages: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            body = pages.get(self.path)
            self.send_response(200 if body else 500)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((body or "broken").encode())

    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, args=(0.01,))
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/"
    rules = CrawlRules(start_urls=(url,), allowed_domains=("127.0.0.1",))
    monkeypatch.setattr(operations, "RULES", rules)
    pages["url"] = url
    try:
        yield pages
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


async def test_a_crawl_that_gets_nothing_leaves_the_sitemap_as_it_was(
    world: World, site: dict[str, str]
) -> None:
    world.map("https://www.nitt.edu/home/a/", "https://www.nitt.edu/home/b/")
    before = world.sitemap.read_bytes()

    with pytest.raises(CrawlError, match="Not one page was fetched"):
        await operations.crawl(world.nitt())

    assert world.sitemap.read_bytes() == before


async def test_a_crawl_adds_up_to_max_pages_new_ones_and_keeps_the_known(
    world: World, site: dict[str, str]
) -> None:
    links = "".join(f"<a href='/{n}'>{n}</a> " for n in "abcd")
    text = paragraph("the site")
    site["/"] = page(text + links)
    for n in "abc":  # "d" is broken, which must not lose what else was found
        site[f"/{n}"] = page(text)
    world.map("https://www.nitt.edu/home/old/")
    nitt = world.nitt()
    nitt.deps.settings.crawl_max_pages = 1  # the setting's cap is off with `max_pages`

    assert (await operations.crawl(nitt, max_pages=3)).pages_found == 4
    urls = [e["url"] for e in json.loads(world.sitemap.read_text(encoding="utf-8"))]
    assert urls[0] == "https://www.nitt.edu/home/old/" and len(urls) == 4


# --- flush --------------------------------------------------------------------------------


async def test_flush_empties_the_tables_the_apps_files_and_the_sitemap(world: World) -> None:
    nitt = await fill(world)
    assert await counts(world) == [2, 1, 1, 1]
    assert await operations.stored_counts(nitt) == {
        "chunk": 2,
        "noticeversion": 1,
        "notice": 1,
        "sitepage": 1,
    }
    version = await nitt.corpus.version()
    files = [k for k in world.bucket.objects if k.startswith(("notices/", "pages/"))]
    assert len(files) == 2

    done = await operations.flush(nitt)

    assert done.model_dump() == {
        "tables_cleared": ["chunk", "noticeversion", "notice", "sitepage"],
        "objects_removed": 2,
        "storage_error": None,
        "sitemap_reset": True,
    }
    assert await counts(world) == [0, 0, 0, 0]
    assert sorted(world.bucket.objects) == ["converted/abc.md", "elsewhere/x"]
    assert json.loads(world.sitemap.read_text(encoding="utf-8")) == []
    assert await nitt.corpus.version() == version + 1


async def test_flush_clears_all_tables_or_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    nitt = await fill(world)
    real = operations.delete

    def fails_last(model: Any) -> Any:
        if model is SitePage:
            raise RuntimeError("stopped here")
        return real(model)

    monkeypatch.setattr(operations, "delete", fails_last)
    with pytest.raises(RuntimeError):
        await operations.flush(nitt)

    assert await counts(world) == [2, 1, 1, 1]
    assert any(k.startswith("pages/") for k in world.bucket.objects)
    assert json.loads(world.sitemap.read_text(encoding="utf-8"))


@pytest.mark.parametrize("trouble", ["down", "refused"])
async def test_flush_clears_the_database_when_storage_fails(world: World, trouble: str) -> None:
    nitt = await fill(world)
    if trouble == "down":
        world.bucket.down = True
    else:
        world.bucket.refused = {k for k in world.bucket.objects if k.startswith("pages/")}

    done = await operations.flush(nitt)

    assert await counts(world) == [0, 0, 0, 0]
    # A listing that fails deletes nothing; a delete that fails may have deleted others.
    assert done.objects_removed == (0 if trouble == "down" else None)
    assert done.sitemap_reset
    assert done.storage_error and "AccessDenied" in done.storage_error
    assert "PROVIDER-WORDS" not in done.storage_error and "AKIA1" not in done.storage_error


async def test_an_interrupted_flush_leaves_only_files_that_the_next_one_removes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    nitt = await fill(world)

    async def interrupted(prefix: str = "") -> list[str]:
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(nitt.store, "list_keys", interrupted)
        with pytest.raises(asyncio.CancelledError):
            await operations.flush(nitt)

    assert await counts(world) == [0, 0, 0, 0]
    assert json.loads(world.sitemap.read_text(encoding="utf-8")) == []
    assert (await operations.flush(nitt)).objects_removed == 2


async def test_a_sitemap_that_cannot_be_written_is_reported_and_the_files_still_go(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    nitt = await fill(world)

    def refuse(path: Path, entries: Any) -> None:
        raise PermissionError(13, "SYSTEM-WORDS", str(path))

    monkeypatch.setattr(operations, "write_sitemap", refuse)
    done = await operations.flush(nitt)

    assert (done.sitemap_reset, done.objects_removed, done.storage_error) == (False, 2, None)
    assert await counts(world) == [0, 0, 0, 0]
    assert "SYSTEM-WORDS" not in done.model_dump_json()


async def test_flush_without_configured_storage(world: World) -> None:
    nitt = await fill(world)
    bare = Nitt(nitt.deps, nitt.settings, store=FileStore(nitt.deps.settings))

    done = await operations.flush(bare)

    assert await counts(world) == [0, 0, 0, 0]
    assert done.storage_error and "STORAGE_ENDPOINT" in done.storage_error


async def test_a_cached_answer_is_not_used_after_a_flush(world: World) -> None:
    nitt = await fill(world)
    deps = nitt.deps
    prompt = AnswerPrompt(system="Answer.", rewrite="Rewrite.", no_answer="I do not know.")
    answerer = Answerer(
        nitt.corpus,
        deps.llm,
        Cache(fakeredis.FakeAsyncRedis()),
        deps.clock,
        prompt=prompt,
        settings=deps.settings,
    )
    world.llm.push("The hostels are open [1].")
    first = await answerer.ask("What about the hostels?")
    assert (await answerer.ask("What about the hostels?")).text == first.text  # from the cache

    await operations.flush(nitt)

    assert (await answerer.ask("What about the hostels?")).text == "I do not know."


# --- reembed ------------------------------------------------------------------------------


def watch_reindex(world: World, nitt: Nitt) -> list[str]:
    """Note each rebuild of the index, and that the lock is held while it runs."""
    rebuilt: list[str] = []
    real = nitt.corpus.reindex

    async def reindex() -> None:
        with pytest.raises(Conflict):
            async with world.db.exclusive("NITT update"):
                pass
        rebuilt.append("index")
        await real()

    nitt.corpus.reindex = reindex  # type: ignore[method-assign]
    return rebuilt


async def age(world: World) -> None:
    async with world.db.session() as s, s.begin():
        await s.execute(update(Chunk).values(embedded_with="an older model"))


async def test_reembed_rebuilds_the_index_only_if_rows_changed(world: World) -> None:
    nitt = await fill(world)
    rebuilt = watch_reindex(world, nitt)

    assert await operations.reembed(nitt) == 0
    assert rebuilt == []
    await age(world)
    assert await operations.reembed(nitt) == 2
    assert rebuilt == ["index"]


async def test_reembed_that_is_stopped_keeps_what_was_done(world: World) -> None:
    async with world.db.session() as s, s.begin():
        s.add_all(
            Chunk(
                source="site_pages",
                item_id=i,
                chunk_index=0,
                content=f"text number-{i:02}",
                headings="",
                embedding=[1.0] * 1024,
                embedded_with="an older model",
            )
            for i in range(60)
        )
    nitt = world.nitt()
    rebuilt = watch_reindex(world, nitt)
    world.llm.fail, world.llm.fail_on = LLMQuotaError("out of quota"), "number-55"

    with pytest.raises(LLMQuotaError):
        await operations.reembed(nitt)

    model = world.llm.embed_id
    assert sum(c.embedded_with == model for c in await world.rows(Chunk)) == 50
    assert rebuilt == ["index"]
    world.llm.fail = None
    assert await operations.reembed(nitt) == 10


async def test_reembed_without_a_model_changes_nothing(world: World) -> None:
    nitt = await fill(world)
    await age(world)
    rebuilt = watch_reindex(world, nitt)
    world.llm.enabled = False

    with pytest.raises(LLMDisabledError):
        await operations.reembed(nitt)

    assert rebuilt == []


def broken_index() -> OperationalError:
    return OperationalError("REINDEX", {}, Exception("DRIVER-WORDS"))


async def stale_rows(world: World, count: int) -> None:
    async with world.db.session() as s, s.begin():
        s.add_all(
            Chunk(
                source="site_pages",
                item_id=i,
                chunk_index=0,
                content=f"text number-{i:02}",
                headings="",
                embedding=[1.0] * 1024,
                embedded_with="an older model",
            )
            for i in range(count)
        )


async def test_a_failed_rebuild_says_that_the_embedding_was_stored(world: World) -> None:
    await stale_rows(world, 2)
    nitt = world.nitt()

    async def reindex() -> None:
        raise broken_index()

    nitt.corpus.reindex = reindex  # type: ignore[method-assign]
    with pytest.raises(LynxError, match="stored and searches stay correct") as caught:
        await operations.reembed(nitt)

    assert "DRIVER-WORDS" not in caught.value.message
    assert all(c.embedded_with == world.llm.embed_id for c in await world.rows(Chunk))


async def test_a_failed_rebuild_does_not_hide_why_the_run_stopped(world: World) -> None:
    await stale_rows(world, 60)
    nitt = world.nitt()

    async def reindex() -> None:
        raise broken_index()

    nitt.corpus.reindex = reindex  # type: ignore[method-assign]
    world.llm.fail, world.llm.fail_on = LLMQuotaError("out of quota"), "number-55"

    with pytest.raises(LLMQuotaError):
        await operations.reembed(nitt)


async def test_a_database_error_after_stored_batches_still_rebuilds_the_index(
    world: World,
) -> None:
    await stale_rows(world, 60)
    nitt = world.nitt()
    rebuilt = watch_reindex(world, nitt)
    lost = OperationalError("UPDATE", {}, Exception("gone"))
    world.llm.fail, world.llm.fail_on = lost, "number-55"

    with pytest.raises(OperationalError):
        await operations.reembed(nitt)

    assert rebuilt == ["index"]


# --- monitoring ---------------------------------------------------------------------------


async def test_each_update_is_reported_with_its_numbers(
    world: World, crawls: Crawls, caplog: pytest.LogCaptureFixture
) -> None:
    nitt = await fill(world)
    caplog.set_level("INFO", logger="lynx")
    await operations.refresh(nitt)
    crawls.fail = RuntimeError("secret")
    with pytest.raises(RuntimeError):
        await operations.crawl(nitt)
    runs = [(e, f) for _, e, f in (r.lynx for r in caplog.records) if e.startswith("run.")]
    assert [(event, fields["run"]) for event, fields in runs] == [
        ("run.done", "nitt.crawl"),
        ("run.done", "nitt.pages"),
        ("run.done", "nitt.notices"),
        ("run.failed", "nitt.crawl"),
    ]
    assert (runs[0][1]["pages_found"], runs[2][1]["unchanged"]) == (1, 1)
    assert "secret" not in str(runs)
    sizes = await operations.sizes(nitt)
    assert (sizes["notice"], sizes["sitepage"]) == (1, 1) and sizes["database_mb"] > 0
