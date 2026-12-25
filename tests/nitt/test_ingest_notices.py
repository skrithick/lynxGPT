# ruff: noqa: DTZ001 - stored times are naive UTC
"""Notices: what is new, changed or unchanged, what it costs, and what one bad file or a missing
key does to a run."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ingest_fakes import (
    HOST,
    HTML,
    NAIVE_NOW,
    World,
    geese_hash,
    geese_html,
    geese_pdf,
    make_pdf,
    mixed_pdf,
    page,
    paragraph,
    scan_pdf,
    text_pdf,
)

from lynxlib.core.errors import (
    ConfigError,
    LLMAuthError,
    LLMCallError,
    LLMDisabledError,
    LLMQuotaError,
    ServiceUnavailable,
)
from lynxlib.db import Database
from lynxlib.documents import content_hash
from lynxlib.fetch import FetchError
from lynxlib.retrieval.models import Chunk
from lynxlib.storage import StorageError
from nitt.answers import NEWEST_NOTICES
from nitt.ingest import IngestSummary, ingest_notices, ingest_site
from nitt.models import Notice, NoticeVersion, SitePage
from nitt.rules import NOTICES_URL, PREVIOUS_NOTICES_URL

LONG_AGO = datetime(2026, 1, 1)


@pytest.fixture
def world(db: Database, tmp_path: Path) -> World:
    return World(db, tmp_path)


def summary(new: int = 0, changed: int = 0, unchanged: int = 0, failed: int = 0) -> IngestSummary:
    return IngestSummary(new=new, changed=changed, unchanged=unchanged, failed=failed)


async def run(world: World, **kw: Any) -> IngestSummary:
    return await ingest_notices(world.nitt(), **kw)


def one_notice(world: World, topic: str, *, title: str = "Fees", name: str = "n1") -> str:
    url = world.site.put(f"/n/{name}", page(paragraph(topic), title))
    world.site.notices(url)
    return url


def scans(world: World, count: int) -> list[str]:
    """Notices that are scans, each to be converted."""
    urls = [world.site.put(f"/n/{i}.pdf", scan_pdf(f"scan {i}")) for i in range(1, count + 1)]
    world.site.notices(*urls)
    return urls


async def stored_by_geese(world: World, url: str, hash_: str, text: str = "stored text") -> None:
    async with world.db.session() as s, s.begin():
        notice = Notice(
            canonical_url=url, title="Old", current_hash=hash_, version_count=1,
            first_seen_at=LONG_AGO, last_checked_at=LONG_AGO,
        )  # fmt: skip
        s.add(notice)
        await s.flush()
        s.add(NoticeVersion(
            notice_id=notice.id, version_no=1, content_hash=hash_,
            raw_snapshot_key="notices/old", text=text, created_at=LONG_AGO,
        ))  # fmt: skip


async def test_new_then_unchanged_then_changed(world: World) -> None:
    urls = [world.site.put(f"/n/{i}", page(paragraph(f"first {i}"), "Fees")) for i in (1, 2)]
    world.site.notices(*urls)

    assert await run(world) == summary(new=2)
    assert len(world.bucket.puts) == 2
    sent = len(world.llm.embedded)
    assert sent

    world.clock.advance(hours=1)
    assert await run(world) == summary(unchanged=2)
    assert (len(world.llm.embedded), len(world.bucket.puts)) == (sent, 2)
    later = NAIVE_NOW + timedelta(hours=1)
    assert [n.last_checked_at for n in await world.rows(Notice)] == [later, later]

    for i, url in enumerate(urls, start=1):
        world.site.put(url, page(paragraph(f"second {i}"), "Fees"))
    assert await run(world) == summary(changed=2)
    assert [n.version_count for n in await world.rows(Notice)] == [2, 2]
    assert sorted(v.version_no for v in await world.rows(NoticeVersion)) == [1, 1, 2, 2]


async def test_what_is_stored_for_a_notice(world: World) -> None:
    html = page(f"<p>Date: 07.05.2026</p>{paragraph('fees')}", "Hostel fees")
    url = one_notice(world, "unused")
    world.site.put(url, html)

    await run(world)

    [notice] = await world.rows(Notice)
    [version] = await world.rows(NoticeVersion)
    expected = geese_hash(geese_html(html, url))
    assert (notice.canonical_url, notice.title) == (url, "Hostel fees")
    assert notice.published_at == datetime(2026, 5, 7)
    assert notice.current_hash == version.content_hash == expected
    assert (notice.first_seen_at, notice.last_checked_at, version.created_at) == (NAIVE_NOW,) * 3
    assert version.text == geese_html(html, url)
    assert version.raw_snapshot_key == f"notices/{expected}.html"
    assert world.bucket.objects[version.raw_snapshot_key] == html.encode()
    chunks = await world.rows(Chunk)
    assert {(c.source, c.item_id) for c in chunks} == {("notices", notice.id)}
    assert chunks[0].content.startswith("Notice, issued 07 May 2026: Hostel fees\n")


async def test_the_title_is_the_own_one_else_the_first_line_else_the_file_name(
    world: World,
) -> None:
    own = world.site.put("/n/own", page(paragraph("one"), "Own title"))
    untitled = world.site.put("/n/untitled", page(f"<h3>First line</h3>{paragraph('two')}", ""))
    empty = world.site.put("/n/empty", page("", ""))
    pdf = world.site.put("/n/Fee%20Policy_2026.pdf", text_pdf("fees"))
    world.site.notices(own, untitled, empty, pdf)
    world.key = ""

    await run(world)

    assert [n.title for n in await world.rows(Notice)] == [
        "Own title",
        "First line",
        "empty",
        "Fee Policy 2026",
    ]


async def test_rows_written_by_geese_are_unchanged_and_cost_nothing(world: World) -> None:
    attached, scan = text_pdf("attached"), scan_pdf("signed")
    html = page(
        f"{paragraph('admissions')}<a href='/f/a.pdf'>A</a><a href='/f/scan.pdf'>S</a>"
        "<a href='/f/a.pdf'>A again</a>"
    )
    with_files = world.site.put("/n/files", html)
    world.site.put("/f/a.pdf", attached)
    world.site.put("/f/scan.pdf", scan)
    direct = world.site.put("/n/direct.pdf", scan_pdf("direct"))
    layered = world.site.put("/n/layered.pdf", text_pdf("layered"))
    thin_html = page("<p>Loading</p>")
    thin = world.site.put("/n/thin", thin_html)
    world.site.notices(with_files, direct, layered, thin)
    await stored_by_geese(
        world,
        with_files,
        # The page's body, then each attachment in the page's order, the repeated one twice.
        geese_hash(
            geese_html(html, with_files),
            geese_pdf(attached),
            hashlib.sha256(scan).hexdigest(),
            geese_pdf(attached),
        ),
    )
    await stored_by_geese(world, direct, geese_hash(hashlib.sha256(scan_pdf("direct")).hexdigest()))
    await stored_by_geese(world, layered, geese_hash(geese_pdf(text_pdf("layered"))))
    await stored_by_geese(world, thin, geese_hash(geese_html(thin_html, thin)))

    assert await run(world) == summary(unchanged=4)

    assert (world.llm.calls, world.ocr, world.bucket.puts, world.bucket.gets) == ([], [], [], [])
    assert [n.last_checked_at for n in await world.rows(Notice)] == [NAIVE_NOW] * 4
    assert await world.rows(Chunk) == []
    assert world.site.asked.count(f"{HOST}/f/a.pdf") == 1


async def test_a_changed_paragraph_embeds_only_the_changed_chunks(world: World) -> None:
    def notice(last: str) -> str:
        sections = "".join(
            f"<h2>Part {n}</h2><p>{f'{word} detail. ' * 100}</p>"
            for n, word in enumerate(("alpha", "beta", last), start=1)
        )
        return page(sections, "Rules")

    url = one_notice(world, "unused")
    world.site.put(url, notice("gamma"))
    await run(world)
    first = len(world.llm.embedded)

    world.site.put(url, notice("delta"))
    assert await run(world) == summary(changed=1)

    again = world.llm.embedded[first:]
    assert first >= 3
    assert len(again) == 1 and "delta" in again[0]
    assert len(await world.rows(Chunk)) == first


async def test_a_failed_embedding_stores_nothing_and_the_next_run_retries(world: World) -> None:
    one_notice(world, "fees")
    world.llm.fail = LLMCallError("rate limited")

    assert await run(world) == summary(failed=1)
    assert await world.rows(Notice) == await world.rows(NoticeVersion) == []

    world.llm.fail = None
    assert await run(world) == summary(new=1)


async def test_no_transaction_is_open_during_a_model_or_storage_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    depth = 0
    opened: list[int] = []
    session = world.db.session

    @asynccontextmanager
    async def counted() -> Any:
        nonlocal depth
        async with session() as s:
            depth += 1
            try:
                yield s
            finally:
                depth -= 1

    def check() -> None:
        opened.append(depth)

    monkeypatch.setattr(world.db, "session", counted)
    world.llm.on_call = world.bucket.on_call = check
    scans(world, 2)

    assert await run(world) == summary(new=2)
    assert opened and set(opened) == {0}


# --- errors that end the run --------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        LLMQuotaError("quota"),
        LLMAuthError("bad key"),
        LLMDisabledError("off"),
        ConfigError("setting"),
        asyncio.CancelledError(),
    ],
)
async def test_a_stopping_error_keeps_what_is_done_and_converts_no_more(
    world: World, error: BaseException
) -> None:
    urls = scans(world, 5)
    await stored_by_geese(
        world, urls[0], geese_hash(hashlib.sha256(scan_pdf("scan 1")).hexdigest())
    )
    more = [world.site.put(f"/n/{i}.pdf", scan_pdf(f"scan {i}")) for i in range(6, 41)]
    world.site.notices(*urls, *more)
    world.llm.fail, world.llm.fail_on = error, urls[3]  # the converted text names its file

    with pytest.raises(type(error)):
        await run(world)

    assert world.converted == urls[1:4]  # nothing after the one that failed
    notices = await world.rows(Notice)
    assert [n.canonical_url for n in notices] == urls[:3]
    assert notices[0].last_checked_at == NAIVE_NOW  # the batch is written all the same
    assert len(world.site.asked) < 41  # what was still queued was dropped


async def test_a_storage_failure_ends_the_run(world: World) -> None:
    urls = scans(world, 5)
    third = geese_hash(hashlib.sha256(scan_pdf("scan 3")).hexdigest())
    world.bucket.broken = lambda key: key == f"notices/{third}.pdf"

    with pytest.raises(StorageError):
        await run(world)

    assert [n.canonical_url for n in await world.rows(Notice)] == urls[:2]
    assert world.converted == urls[:3]


async def test_the_stopping_error_survives_a_failed_timestamp_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = scans(world, 2)
    await stored_by_geese(
        world, urls[0], geese_hash(hashlib.sha256(scan_pdf("scan 1")).hexdigest())
    )

    def broken() -> Any:
        raise OSError("database gone")

    def fail() -> None:
        monkeypatch.setattr(world.db, "session", broken)

    world.llm.fail, world.llm.on_call = LLMQuotaError("quota"), fail

    with pytest.raises(LLMQuotaError):
        await run(world)


async def test_nothing_is_fetched_when_the_model_is_off(world: World) -> None:
    one_notice(world, "fees")
    world.llm.enabled = False

    with pytest.raises(LLMDisabledError):
        await run(world)

    assert world.site.asked == []


async def test_nothing_is_fetched_when_storage_is_unusable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    one_notice(world, "fees")

    def refuse() -> None:
        raise ConfigError("no bucket")

    monkeypatch.setattr(world.bucket, "head_bucket", lambda **kw: refuse())

    with pytest.raises(ConfigError):
        await run(world)

    assert world.site.asked == []


async def test_a_list_that_cannot_be_fetched_is_an_error(world: World) -> None:
    with pytest.raises(FetchError):
        await run(world)


async def test_another_error_is_counted_and_the_rest_goes_on(world: World) -> None:
    urls = scans(world, 3)
    world.llm.fail, world.llm.fail_on = LLMCallError("timeout"), urls[1]

    assert await run(world) == summary(new=2, failed=1)
    assert [n.canonical_url for n in await world.rows(Notice)] == [urls[0], urls[2]]


async def test_case_and_spacing_alone_do_not_embed_an_incomplete_notice_again(
    world: World,
) -> None:
    link = "<a href='/f/a.pdf'>A</a>"
    url = world.site.put("/n/1", page(f"<p>{'The fees are due. ' * 12}</p>{link}"))
    world.site.put("/f/a.pdf", scan_pdf("a scan"))
    world.site.notices(url)
    world.key = ""
    assert await run(world) == summary(new=1)
    done = (len(world.llm.calls), len(world.bucket.puts))

    world.site.put("/n/1", page(f"<p>{'THE  fees are DUE. ' * 12}</p>{link}"))

    assert await run(world) == summary(unchanged=1)
    assert (len(world.llm.calls), len(world.bucket.puts)) == done


# --- conversions --------------------------------------------------------------------------


async def test_without_a_key_a_scan_is_marked_and_converted_once_there_is_one(
    world: World,
) -> None:
    data = make_pdf("Signed")
    url = world.site.put("/n/order.pdf", data)
    world.site.notices(url)
    digest = hashlib.sha256(data).hexdigest()
    hash_ = geese_hash(digest)
    world.key = ""

    assert await run(world) == summary(new=1)
    [notice] = await world.rows(Notice)
    [version] = await world.rows(NoticeVersion)
    assert notice.current_hash == version.content_hash == f"incomplete:{hash_}"
    assert version.text == "Signed"
    assert world.bucket.puts == [f"notices/{hash_}.pdf"]
    sent = len(world.llm.embedded)

    world.clock.advance(hours=1)
    assert await run(world) == summary(unchanged=1)
    assert (len(world.llm.embedded), len(world.bucket.puts)) == (sent, 1)
    [notice] = await world.rows(Notice)
    assert notice.last_checked_at == NAIVE_NOW + timedelta(hours=1)

    world.key = "fc-key"
    world.clock.advance(hours=1)
    assert await run(world) == summary(changed=1)
    [notice] = await world.rows(Notice)
    [version] = await world.rows(NoticeVersion)
    assert (notice.current_hash, notice.version_count) == (hash_, 1)
    assert (version.version_no, version.content_hash) == (1, hash_)
    assert version.text == world.bucket.objects[f"converted/{content_hash(digest)}.md"].decode()
    assert version.text.startswith("Converted text of")
    assert (notice.first_seen_at, version.created_at) == (NAIVE_NOW, NAIVE_NOW)
    assert any("Converted text" in c.content for c in await world.rows(Chunk))
    assert world.ocr[0]["parsers"] == [{"type": "pdf", "mode": "ocr"}]


async def test_a_failed_embedding_does_not_pay_for_the_conversion_twice(world: World) -> None:
    scans(world, 1)
    world.llm.fail = LLMCallError("timeout")
    assert await run(world) == summary(failed=1)

    world.llm.fail = None
    assert await run(world) == summary(new=1)

    assert len(world.ocr) == 1


async def test_redo_scans_converts_a_scan_that_has_no_stored_conversion(world: World) -> None:
    data = scan_pdf("cut at ten pages")
    url = world.site.put("/n/long.pdf", data)
    world.site.notices(url)
    hash_ = geese_hash(hashlib.sha256(data).hexdigest())
    await stored_by_geese(world, url, hash_, text="only ten pages")

    assert await run(world) == summary(unchanged=1)
    assert world.ocr == []

    world.key = ""
    assert await run(world, redo_scans=True) == summary(unchanged=1)
    [notice] = await world.rows(Notice)
    assert (notice.current_hash, notice.version_count) == (hash_, 1)  # the good text is kept
    assert world.bucket.puts == [] and world.llm.calls == []

    world.key = "fc-key"
    assert await run(world, redo_scans=True) == summary(changed=1)
    [notice] = await world.rows(Notice)
    assert (notice.current_hash, notice.version_count) == (hash_, 2)
    assert (await world.rows(NoticeVersion))[-1].text.startswith("Converted text of")

    paid = (len(world.ocr), len(world.llm.calls), len(world.bucket.puts))
    assert await run(world, redo_scans=True) == summary(unchanged=1)
    assert (len(world.ocr), len(world.llm.calls), len(world.bucket.puts)) == paid
    assert paid[0] == 1
    [notice] = await world.rows(Notice)
    assert notice.version_count == 2
    assert next(v.text for v in await world.rows(NoticeVersion)) == "only ten pages"


async def cut_scan(world: World) -> str:
    """A scan of which the earlier backend stored only the start."""
    data = scan_pdf("cut at ten pages")
    url = world.site.put("/n/long.pdf", data)
    world.site.notices(url)
    await stored_by_geese(
        world, url, geese_hash(hashlib.sha256(data).hexdigest()), text="only ten pages"
    )
    return url


async def assert_redone(world: World) -> None:
    for notice in await world.rows(Notice):
        versions = [v for v in await world.rows(NoticeVersion) if v.notice_id == notice.id]
        assert [v.version_no for v in versions] == [1, 2]
        assert versions[-1].text.startswith("Converted text of")
        assert not notice.current_hash.startswith("incomplete:")


async def test_a_redo_that_was_not_embedded_is_finished_by_the_next_redo(world: World) -> None:
    await cut_scan(world)
    world.llm.fail = LLMQuotaError("quota")
    with pytest.raises(LLMQuotaError):
        await run(world, redo_scans=True)

    world.llm.fail = None
    assert await run(world, redo_scans=True) == summary(changed=1)
    await assert_redone(world)
    assert len(world.ocr) == 1


async def test_a_redo_without_database_writes_is_finished_by_the_next_redo(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await cut_scan(world)

    def gone() -> Any:
        raise OSError("read-only")

    monkeypatch.setattr(world.db, "session", gone)
    assert await run(world, redo_scans=True) == summary(failed=1)

    monkeypatch.undo()
    assert await run(world, redo_scans=True) == summary(changed=1)
    await assert_redone(world)
    assert len(world.ocr) == 1


async def test_a_redo_cancelled_as_the_conversion_is_stored_is_finished_by_the_next(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await cut_scan(world)
    put = world.bucket.put_object

    def put_then_cancel(**kw: Any) -> None:
        put(**kw)
        raise asyncio.CancelledError

    monkeypatch.setattr(world.bucket, "put_object", put_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        await run(world, redo_scans=True)

    monkeypatch.undo()
    assert await run(world, redo_scans=True) == summary(changed=1)
    await assert_redone(world)
    assert len(world.ocr) == 1


async def test_a_redo_updates_every_row_that_shares_a_scan(world: World) -> None:
    data = scan_pdf("shared")
    hash_ = geese_hash(hashlib.sha256(data).hexdigest())
    urls = [world.site.put(f"/n/{name}.pdf", data) for name in ("one", "two")]
    in_the_site = world.site.put("/f/shared.pdf", data)
    world.site.notices(*urls)
    world.map(in_the_site)
    for url in urls:
        await stored_by_geese(world, url, hash_, text="only ten pages")
    async with world.db.session() as s, s.begin():
        s.add(SitePage(
            url=in_the_site, title="Old", content_type="pdf", snapshot_key="pages/old",
            content_hash=hash_, last_scraped_at=LONG_AGO,
        ))  # fmt: skip

    assert await run(world, redo_scans=True) == summary(changed=2)
    assert (await ingest_site(world.nitt(), redo_scans=True)).scraped == 1

    await assert_redone(world)
    assert any(c.source == "site_pages" for c in await world.rows(Chunk))
    assert len(world.ocr) == 1
    sent = len(world.llm.calls)
    await ingest_site(world.nitt(), redo_scans=True)
    assert (len(world.ocr), len(world.llm.calls)) == (1, sent)


async def test_what_is_converted_is_used_while_another_attachment_still_fails(
    world: World,
) -> None:
    html = page(f"{paragraph('fees')}<a href='/f/a.pdf'>A</a><a href='/f/b.pdf'>B</a>")
    url = world.site.put("/n/1", html)
    a = world.site.put("/f/a.pdf", scan_pdf("first scan"))
    b = world.site.put("/f/b.pdf", scan_pdf("second scan"))
    world.site.notices(url)
    world.key = ""
    await run(world)
    [before] = await world.rows(Notice)

    world.key = "fc-key"
    world.ocr_status[b] = 403
    assert await run(world) == summary(changed=1)

    [notice] = await world.rows(Notice)
    [version] = await world.rows(NoticeVersion)
    assert notice.current_hash == version.content_hash == before.current_hash
    assert notice.current_hash.startswith("incomplete:")
    assert f"Converted text of {a}" in version.text and "second scan" in version.text
    assert any(f"Converted text of {a}" in c.content for c in await world.rows(Chunk))

    done = (len(world.llm.calls), len(world.bucket.puts))
    assert await run(world) == summary(unchanged=1)
    assert (len(world.llm.calls), len(world.bucket.puts)) == done


async def test_a_scan_that_cannot_be_read_is_given_up_after_three_runs(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    data = scan_pdf("unreadable")
    urls = [world.site.put(f"/n/{name}.pdf", data) for name in ("one", "two")]
    world.site.notices(*urls)
    world.ocr_status = dict.fromkeys(urls, 400)

    for asked in (1, 2):
        await run(world)
        assert len(world.ocr) == asked  # once a run, however many notices share the file
    assert "--redo-scans" not in caplog.text
    await run(world)
    assert len(world.ocr) == 3
    assert "--redo-scans" in caplog.text

    assert await run(world) == summary(unchanged=2)
    assert len(world.ocr) == 3

    world.ocr_status = {}
    assert await run(world, redo_scans=True) == summary(changed=2)
    assert len(world.ocr) == 4
    assert not [n for n in await world.rows(Notice) if n.current_hash.startswith("incomplete:")]


async def test_a_refused_key_never_gives_a_scan_up(world: World) -> None:
    [url] = scans(world, 1)
    world.ocr_status[url] = 403

    for _ in range(4):
        await run(world)

    assert len(world.ocr) == 4


async def test_a_file_too_large_for_the_bucket_does_not_end_the_run(world: World) -> None:
    urls = scans(world, 3)
    second = geese_hash(hashlib.sha256(scan_pdf("scan 2")).hexdigest())
    world.bucket.broken = lambda key: key == f"notices/{second}.pdf"
    world.bucket.refusal = "EntityTooLarge"

    assert await run(world) == summary(new=2, failed=1)
    assert [n.canonical_url for n in await world.rows(Notice)] == [urls[0], urls[2]]


async def test_a_database_that_is_gone_ends_the_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = scans(world, 5)

    def lose_it_at_the_second() -> None:
        if len(world.ocr) == 2:
            world.lose_database(monkeypatch)

    world.llm.on_call = lose_it_at_the_second

    with pytest.raises(ServiceUnavailable) as caught:
        await run(world)

    assert "driver detail" not in caught.value.message
    assert isinstance(caught.value.__cause__, OSError)
    assert world.converted == urls[:2]
    assert len(world.llm.calls) == 2


async def test_only_an_unexpected_error_is_logged_with_its_traceback(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    urls = scans(world, 1)

    for error, traced in ((LLMCallError("timeout"), False), (RuntimeError("a bug"), True)):
        caplog.clear()
        world.llm.fail = error
        assert await run(world) == summary(failed=1)
        [record] = [r for r in caplog.records if r.__dict__["lynx"][1] == "ingest.failed"]
        assert record.__dict__["lynx"][2]["item"] == urls[0]
        assert bool(record.exc_info) is traced


@pytest.mark.parametrize(
    ("body", "stored"),
    [
        (page(paragraph("fees")), 1),
        (f"\ufeff\n  <!-- made by hand -->\n<!DOCTYPE HTML>{page(paragraph('fees'))}", 1),
        (b"PK\x03\x04 a zip with <html> inside", 0),
        (b"\xd0\xcf\x11\xe0 an old Word file", 0),
    ],
)
async def test_a_body_without_a_type_must_look_like_html(
    world: World, body: str | bytes, stored: int
) -> None:
    url = world.site.put("/n/untyped", body, "")
    world.site.notices(url)

    assert await run(world) == summary(new=stored, failed=1 - stored)


# --- bad files ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "content_type", "status"),
    [
        (page("<p>The requested page does not exist.</p>"), HTML, 200),
        ("gone", HTML, 404),
        ("broken", HTML, 500),
        ("", HTML, 204),
        (b"%PDF-1.7 and then nothing", "application/pdf", 200),
        (b"PK\x03\x04word", "application/msword", 200),
    ],
)
async def test_a_bad_notice_is_failed_and_not_stored(
    world: World, body: str | bytes, content_type: str, status: int
) -> None:
    bad = world.site.put("/n/bad", body, content_type, status)
    good = world.site.put("/n/good", page(paragraph("fees")))
    world.site.notices(bad, good)

    assert await run(world) == summary(new=1, failed=1)
    assert [n.canonical_url for n in await world.rows(Notice)] == [good]
    assert len(world.bucket.puts) == 1


async def test_a_pdf_sent_as_a_download_is_read_as_a_pdf(world: World) -> None:
    url = world.site.put("/n/file.pdf", text_pdf("fees"), "application/octet-stream")
    world.site.notices(url)

    assert await run(world) == summary(new=1)
    assert world.bucket.puts[0].endswith(".pdf")


@pytest.mark.parametrize(
    ("body", "content_type", "status"),
    [
        ("gone", HTML, 404),
        ("gone", HTML, 410),
        (b"%PDF-1.7 and then nothing", "application/pdf", 200),
        (page("<p>Page Not Found</p>"), HTML, 200),
    ],
)
async def test_a_dead_or_damaged_attachment_is_left_out(
    world: World, body: str | bytes, content_type: str, status: int
) -> None:
    html = page(f"{paragraph('fees')}<a href='/f/bad.pdf'>B</a><a href='/f/good.pdf'>G</a>")
    url = world.site.put("/n/1", html)
    world.site.put("/f/bad.pdf", body, content_type, status)
    world.site.put("/f/good.pdf", text_pdf("the good one"))
    world.site.notices(url)

    assert await run(world) == summary(new=1)
    [notice] = await world.rows(Notice)
    assert notice.current_hash == geese_hash(
        geese_html(html, url), geese_pdf(text_pdf("the good one"))
    )


async def test_an_attachment_that_cannot_be_fetched_now_fails_the_notice(world: World) -> None:
    url = world.site.put("/n/1", page(f"{paragraph('fees')}<a href='/f/a.pdf'>A</a>"))
    world.site.put("/f/a.pdf", "busy", HTML, 503)
    world.site.notices(url)

    assert await run(world) == summary(failed=1)
    assert await world.rows(Notice) == []


async def test_links_that_leave_the_institute_are_left_out(world: World) -> None:
    outside = "https://example.org/a.pdf"
    moved = f"{HOST}/n/moved"
    world.site.redirects[moved] = "https://example.org/notice"
    world.site.redirects[f"{HOST}/f/moved.pdf"] = outside
    html = page(f"{paragraph('fees')}<a href='{outside}'>O</a><a href='/f/moved.pdf'>M</a>")
    url = world.site.put("/n/1", html)
    world.site.notices("https://example.org/notice", moved, url)

    assert await run(world) == summary(new=1)

    [notice] = await world.rows(Notice)
    assert notice.current_hash == geese_hash(geese_html(html, url))
    assert not [u for u in world.site.asked if "example.org" in u]


async def test_a_dead_list_gives_no_notices(world: World) -> None:
    world.site.put(NOTICES_URL, page("<p>No page found</p>"))

    assert await run(world) == summary()


# --- a file with some unread pages --------------------------------------------------------


async def test_the_unread_pages_of_a_file_are_read_once_and_stored_with_the_rest(
    world: World,
) -> None:
    world.site.notices(world.site.put("/n/loan.pdf", mixed_pdf("loans")))

    assert await run(world) == summary(new=1)
    [version] = await world.rows(NoticeVersion)
    assert version.text.index("This is about loans.") < version.text.index("Text of the unread")
    assert (len(world.uploads), world.ocr) == (1, [])

    assert await run(world) == summary(unchanged=1)
    assert await run(world, redo_scans=True) == summary(unchanged=1)
    assert len(world.uploads) == 1


async def test_a_file_with_unread_pages_is_finished_once_there_is_a_key(world: World) -> None:
    world.site.notices(world.site.put("/n/loan.pdf", mixed_pdf("loans")))
    world.key = ""
    assert await run(world) == summary(new=1)
    [notice] = await world.rows(Notice)
    assert notice.current_hash.startswith("incomplete:")

    world.key = "fc-key"
    assert await run(world) == summary(changed=1)
    [version] = await world.rows(NoticeVersion)
    assert "Text of the unread page" in version.text


# --- the previous list --------------------------------------------------------------------


def previous(world: World, *names: str) -> list[str]:
    urls = [world.site.put(f"/p/{n}", page(paragraph(n), "Old")) for n in names]
    items = "".join(f"<li><a href='{url}'>A notice</a></li>" for url in urls)
    world.site.put(PREVIOUS_NOTICES_URL, page(f"<h2>Before</h2><ul>{items}</ul>"))
    return urls


async def test_recent_previous_notices_are_read_once_after_the_current_ones(world: World) -> None:
    current = one_notice(world, "fees")
    recent, old, undated = previous(world, "Fees_Jan2025.pdf", "Exam-2019.pdf", "seating.pdf")

    assert await run(world) == summary(new=2)
    assert not {old, undated} & set(world.site.asked)

    world.site.asked.clear()
    assert await run(world) == summary(unchanged=1)
    assert current in world.site.asked
    assert recent not in world.site.asked


async def test_an_unreadable_previous_list_does_not_stop_the_current_notices(world: World) -> None:
    one_notice(world, "fees")
    world.site.put(PREVIOUS_NOTICES_URL, "down", status=503)

    assert await run(world) == summary(new=1)


async def test_previous_notices_do_not_hide_an_empty_current_list(world: World) -> None:
    world.site.notices()
    previous(world, "Fees_Jan2025.pdf")

    assert await run(world) == summary()


# --- a page cap ---------------------------------------------------------------------------


async def test_a_scan_converted_under_a_page_cap_is_converted_whole_once_it_is_lifted(
    world: World,
) -> None:
    data = scan_pdf("forty two pages")
    url = world.site.put("/n/long.pdf", data)
    world.site.notices(url)
    world.max_pages = 10
    assert await run(world) == summary(new=1)
    assert (await world.rows(NoticeVersion))[0].text.startswith("Text of the first 10 pages")

    world.max_pages = 0
    assert await run(world) == summary(unchanged=1)
    assert await run(world, redo_scans=True) == summary(changed=1)
    [first, second] = await world.rows(NoticeVersion)
    assert (second.version_no, first.content_hash) == (2, second.content_hash)
    assert second.text.startswith("Converted text of")
    assert f"converted/{content_hash(hashlib.sha256(data).hexdigest())}.md" in world.bucket.objects

    paid = (len(world.ocr), len(world.llm.calls))
    assert await run(world, redo_scans=True) == summary(unchanged=1)
    assert (len(world.ocr), len(world.llm.calls)) == paid == (2, paid[1])


async def test_a_cap_set_later_still_uses_a_whole_conversion(world: World) -> None:
    scans(world, 1)
    await run(world)

    world.max_pages = 10
    assert await run(world, redo_scans=True) == summary(unchanged=1)
    assert len(world.ocr) == 1


async def test_a_capped_scan_that_cannot_be_read_is_given_up_too(world: World) -> None:
    [url] = scans(world, 1)
    world.max_pages = 10
    world.ocr_status[url] = 400

    for _ in range(4):
        await run(world)

    assert len(world.ocr) == 3


# --- a model that keeps failing -----------------------------------------------------------


def fail_except(world: World, *handled: int) -> None:
    """Every embedding fails but the calls of these numbers, counted from 1."""
    calls = 0

    def decide() -> None:
        nonlocal calls
        calls += 1
        world.llm.fail = None if calls in handled else LLMCallError("unfamiliar words")

    world.llm.on_call = decide


async def test_five_model_failures_in_a_row_end_the_run(world: World) -> None:
    urls = scans(world, 40)
    fail_except(world)

    with pytest.raises(LLMCallError, match="unfamiliar words"):
        await run(world)

    assert world.converted == urls[:5]
    assert await world.rows(Notice) == []
    assert len(world.site.asked) < 41


async def test_scattered_model_failures_do_not_end_the_run(world: World) -> None:
    scans(world, 10)
    fail_except(world, 5, 10)

    assert await run(world) == summary(new=2, failed=8)


async def test_an_unchanged_item_resets_the_count(world: World) -> None:
    urls = scans(world, 9)
    digest = hashlib.sha256(scan_pdf("scan 5")).hexdigest()
    await stored_by_geese(world, urls[4], geese_hash(digest))
    fail_except(world)

    assert await run(world) == summary(unchanged=1, failed=8)


async def test_another_kind_of_failure_does_not_reset_the_count(world: World) -> None:
    urls = scans(world, 8)
    world.site.put(urls[4], "gone", HTML, 404)
    fail_except(world)

    with pytest.raises(LLMCallError):
        await run(world)

    assert world.converted == [*urls[:4], urls[5]]


# --- a notice without any text ------------------------------------------------------------


async def latest(world: World) -> list[str]:
    hits = await world.nitt().corpus.leading("notices", order_by=NEWEST_NOTICES, limit=8)
    return [hit.text for hit in hits]


async def test_a_scan_without_text_is_among_the_latest_notices(world: World) -> None:
    url = world.site.put("/n/Fee%20Order.pdf", make_pdf(""))
    world.site.notices(url)
    world.key = ""

    assert await run(world) == summary(new=1)
    assert await latest(world) == ["Notice: Fee Order"]
    [notice] = await world.rows(Notice)
    [version] = await world.rows(NoticeVersion)
    assert version.text == ""
    assert notice.current_hash.startswith("incomplete:")

    sent = len(world.llm.calls)
    assert await run(world) == summary(unchanged=1)
    assert len(world.llm.calls) == sent

    world.key = "fc-key"
    assert await run(world) == summary(changed=1)
    [text] = await latest(world)
    assert "Converted text of" in text
    assert len(await world.rows(Chunk)) == 1


async def test_a_row_without_chunks_is_not_embedded_again(world: World) -> None:
    data = make_pdf("")
    url = world.site.put("/n/old.pdf", data)
    world.site.notices(url)
    hash_ = geese_hash(hashlib.sha256(data).hexdigest())
    await stored_by_geese(world, url, f"incomplete:{hash_}", text="")
    world.key = ""

    for _ in range(2):
        assert await run(world) == summary(unchanged=1)

    assert world.llm.calls == [] and await world.rows(Chunk) == []
