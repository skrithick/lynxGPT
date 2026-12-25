# ruff: noqa: DTZ001 - stored times are naive UTC
"""Site pages: which pages of the sitemap are read, what each costs and what is stored."""

from __future__ import annotations

import hashlib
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
    page,
    paragraph,
    scan_pdf,
    text_pdf,
)

from lynxlib.core.errors import LLMCallError
from lynxlib.db import Database
from lynxlib.documents import content_hash
from lynxlib.retrieval.models import Chunk
from lynxlib.storage import StorageError
from nitt.ingest import SiteIngestSummary, ingest_notices, ingest_site
from nitt.models import SitePage
from nitt.rules import NOTICES_URL, PREVIOUS_NOTICES_URL

LONG_AGO = datetime(2026, 1, 1)


@pytest.fixture
def world(db: Database, tmp_path: Path) -> World:
    return World(db, tmp_path)


def summary(
    scraped: int = 0, unchanged: int = 0, skipped: int = 0, failed: int = 0
) -> SiteIngestSummary:
    return SiteIngestSummary(scraped=scraped, unchanged=unchanged, skipped=skipped, failed=failed)


async def run(world: World, **kw: Any) -> SiteIngestSummary:
    return await ingest_site(world.nitt(), **kw)


def key_of(url: str, ext: str) -> str:
    return f"pages/{hashlib.sha256(url.encode()).hexdigest()[:16]}.{ext}"


def put_pages(world: World, *names: str) -> list[str]:
    urls = [
        world.site.put(f"/home/{n}/", page(paragraph(f"subject {n}"), n.upper())) for n in names
    ]
    world.map(*urls)
    return urls


async def stored_by_geese(world: World, url: str, hash_: str) -> None:
    async with world.db.session() as s, s.begin():
        s.add(SitePage(
            url=url, title="Old", content_type="html", snapshot_key="pages/old",
            content_hash=hash_, last_scraped_at=LONG_AGO,
        ))  # fmt: skip


async def test_a_second_run_skips_an_unchanged_page(world: World) -> None:
    [url] = put_pages(world, "a")

    assert await run(world) == summary(scraped=1)
    sent = len(world.llm.embedded)
    world.clock.advance(hours=1)
    assert await run(world) == summary(unchanged=1)

    assert (len(world.llm.embedded), world.bucket.puts) == (sent, [key_of(url, "html")])
    [row] = await world.rows(SitePage)
    assert row.last_scraped_at == NAIVE_NOW + timedelta(hours=1)


async def test_a_changed_page_replaces_its_row_and_chunks(world: World) -> None:
    [url] = put_pages(world, "a")
    await run(world)
    html = page(paragraph("something else"), "New title")
    world.site.put(url, html)

    assert await run(world) == summary(scraped=1)

    [row] = await world.rows(SitePage)
    assert (row.url, row.title, row.content_type) == (url, "New title", "html")
    assert row.content_hash == geese_hash(geese_html(html, url))
    assert row.snapshot_key == key_of(url, "html")
    assert world.bucket.objects[row.snapshot_key] == html.encode()
    [chunk] = await world.rows(Chunk)
    assert (chunk.source, chunk.item_id) == ("site_pages", row.id)
    assert chunk.content.startswith("New title\n") and "something else" in chunk.content


async def test_pdf_pages(world: World) -> None:
    layered = world.site.put("/f/Fee_Policy.pdf", text_pdf("fees"))
    scan = world.site.put("/f/Order.pdf", scan_pdf("signed"))
    world.map(layered, scan)

    assert await run(world) == summary(scraped=2)

    rows = await world.rows(SitePage)
    assert [(r.title, r.content_type) for r in rows] == [("Fee Policy", "pdf"), ("Order", "pdf")]
    assert [r.snapshot_key for r in rows] == [key_of(layered, "pdf"), key_of(scan, "pdf")]
    assert world.bucket.objects[rows[0].snapshot_key] == text_pdf("fees")
    assert world.converted == [scan]
    digest = hashlib.sha256(scan_pdf("signed")).hexdigest()
    assert f"converted/{content_hash(digest)}.md" in world.bucket.objects


async def test_pages_built_by_javascript_are_rendered_each_for_itself(world: World) -> None:
    urls = [world.site.put(f"/home/{n}/", page("<p>Loading</p>", n)) for n in ("a", "b")]
    world.map(*urls)

    assert await run(world) == summary(scraped=2)

    assert world.converted == urls  # the same local text, yet not the same page
    assert world.ocr[0]["includeTags"] == ["div.inner-content"]
    assert all(c.content.count(u) for c, u in zip(await world.rows(Chunk), urls, strict=True))


async def test_rows_written_by_geese_are_unchanged_and_cost_nothing(world: World) -> None:
    html = page(f"{paragraph('hostels')}<a href='rules.pdf'>Rules</a>")
    thin_html = page("<p>Loading</p>")
    pages = {
        world.site.put("/home/a/", html): geese_hash(geese_html(html, f"{HOST}/home/a/")),
        world.site.put("/home/b/", thin_html): geese_hash(geese_html(thin_html, f"{HOST}/home/b/")),
        world.site.put("/f/t.pdf", text_pdf("t")): geese_hash(geese_pdf(text_pdf("t"))),
        world.site.put("/f/s.pdf", scan_pdf("s")): geese_hash(
            hashlib.sha256(scan_pdf("s")).hexdigest()
        ),
    }
    for url, hash_ in pages.items():
        await stored_by_geese(world, url, hash_)
    world.map(*pages)

    assert await run(world) == summary(unchanged=4)

    assert (world.llm.calls, world.ocr, world.bucket.puts, world.bucket.gets) == ([], [], [], [])
    assert [r.last_scraped_at for r in await world.rows(SitePage)] == [NAIVE_NOW] * 4


async def test_notice_lists_their_children_and_unwanted_pages_are_skipped(world: World) -> None:
    [wanted] = put_pages(world, "a")
    world.map(
        {"url": wanted, "relevance": "low"},
        NOTICES_URL,
        PREVIOUS_NOTICES_URL,
        {"url": f"{HOST}/n/1", "discovered_from": NOTICES_URL},
        {"url": f"{HOST}/n/2", "discovered_from": PREVIOUS_NOTICES_URL},
        {"url": f"{HOST}/n/3", "relevance": "skip"},
    )

    assert await run(world) == summary(scraped=1, skipped=5)
    assert world.site.asked == [wanted]


async def test_the_high_threshold_keeps_only_high_pages(world: World) -> None:
    urls = put_pages(world, "a", "b")
    world.map({"url": urls[0], "relevance": "low"}, urls[1])
    world.threshold = "high"

    assert await run(world) == summary(scraped=1, skipped=1)
    assert world.site.asked == [urls[1]]


async def test_max_new_counts_only_pages_not_in_the_database(world: World) -> None:
    put_pages(world, "a")
    await run(world)
    put_pages(world, "a", "b", "c", "d", "e")

    assert await run(world, max_new=2) == summary(scraped=2)  # b and c; d and e wait
    assert await run(world, max_new=2) == summary(scraped=2)
    assert await run(world, max_new=2) == summary()
    assert await run(world, max_new=0) == summary()
    assert len(await world.rows(SitePage)) == 5


async def test_a_failed_embedding_stores_nothing_and_the_next_run_retries(world: World) -> None:
    put_pages(world, "a")
    world.llm.fail = LLMCallError("rate limited")
    assert await run(world) == summary(failed=1)
    assert await world.rows(SitePage) == []

    world.llm.fail = None
    assert await run(world) == summary(scraped=1)


async def test_bad_pages_are_failed_and_not_stored(world: World) -> None:
    dead = world.site.put("/home/dead/", page("<p>The requested page does not exist.</p>"))
    word = world.site.put("/home/word/", b"PK\x03\x04", "application/msword")
    damaged = world.site.put("/f/damaged.pdf", b"%PDF-1.7 and then nothing")
    error_as_pdf = world.site.put("/f/gone.pdf", page("<p>Page Not Found</p>"), HTML)
    empty = world.site.put("/home/empty/", "", HTML, 204)
    [good] = put_pages(world, "a")
    world.map(f"{HOST}/home/missing/", dead, word, damaged, error_as_pdf, empty, good)

    assert await run(world) == summary(scraped=1, failed=6)
    assert [r.url for r in await world.rows(SitePage)] == [good]


async def test_a_redirect_out_of_the_institute_is_skipped(world: World) -> None:
    moved = f"{HOST}/home/moved/"
    world.site.redirects[moved] = "https://example.org/"
    world.map(moved, "https://example.org/page")

    assert await run(world) == summary(skipped=2)


async def test_a_storage_failure_ends_the_run_with_the_timestamps_written(world: World) -> None:
    urls = put_pages(world, "a", "b", "c", "d")
    await stored_by_geese(
        world, urls[0], geese_hash(geese_html(page(paragraph("subject a"), "A"), urls[0]))
    )
    world.bucket.broken = lambda key: key == key_of(urls[2], "html")

    with pytest.raises(StorageError):
        await run(world)

    rows = await world.rows(SitePage)
    assert [r.url for r in rows] == urls[:2]
    assert rows[0].last_scraped_at == NAIVE_NOW


async def test_redo_scans(world: World) -> None:
    url = world.site.put("/f/long.pdf", scan_pdf("cut"))
    world.map(url)
    hash_ = geese_hash(hashlib.sha256(scan_pdf("cut")).hexdigest())
    await stored_by_geese(world, url, hash_)

    assert await run(world) == summary(unchanged=1)
    assert await run(world, redo_scans=True) == summary(scraped=1)
    sent = len(world.llm.calls)
    assert await run(world, redo_scans=True) == summary(scraped=1)  # rewritten, at no cost

    assert len(world.llm.calls) == sent
    [row] = await world.rows(SitePage)
    assert (row.content_hash, len(world.ocr)) == (hash_, 1)


async def test_without_a_sitemap_nothing_is_read(world: World) -> None:
    assert await run(world) == summary()
    assert world.site.asked == []


async def test_a_file_too_large_for_the_bucket_does_not_end_the_run(world: World) -> None:
    urls = put_pages(world, "a", "b", "c")
    world.bucket.broken = lambda key: key == key_of(urls[1], "html")
    world.bucket.refusal = "EntityTooLarge"

    assert await run(world) == summary(scraped=2, failed=1)
    assert [r.url for r in await world.rows(SitePage)] == [urls[0], urls[2]]


async def test_the_content_type_follows_what_the_page_now_is(world: World) -> None:
    [url] = put_pages(world, "a")
    await run(world)
    world.site.put(url, text_pdf("fees"))

    assert await run(world) == summary(scraped=1)

    [row] = await world.rows(SitePage)
    assert row.content_type == "pdf"


async def test_five_model_failures_in_a_row_end_the_run(world: World) -> None:
    put_pages(world, *"abcdefgh")
    world.llm.fail = LLMCallError("unfamiliar words")

    with pytest.raises(LLMCallError):
        await run(world)

    assert len(world.llm.calls) == 0 and await world.rows(SitePage) == []


async def test_a_page_without_text_is_stored_under_its_title(world: World) -> None:
    titled = world.site.put("/f/Old_Order.pdf", make_pdf(""))
    untitled = world.site.put("/home/blank/", page("", ""))
    world.map(titled, untitled)
    world.key = ""

    assert await run(world) == summary(scraped=2)

    [chunk] = await world.rows(Chunk)
    assert chunk.content == "Old Order"
    sent = len(world.llm.calls)
    assert await run(world) == summary(unchanged=2)
    assert len(world.llm.calls) == sent


async def test_copies_of_a_pdf_are_found_once(world: World) -> None:
    """The same file at three addresses, one of them a notice; and two pages built by JavaScript,
    which look alike before they are rendered."""
    pdf = text_pdf("hostel fees")
    notice = world.site.put("/n/fees.pdf", pdf)
    world.site.notices(notice)
    files = [world.site.put(f"/home/{name}.pdf", pdf) for name in ("fees-a", "fees-b")]
    thin = [world.site.put(f"/home/{n}/", page("<p>Loading</p>", "App")) for n in ("x", "y")]
    world.map(*files, *thin)
    await ingest_notices(world.nitt())
    await run(world)

    hits = await world.nitt().corpus.search("hostel fees", top_k=8, max_distance=2.0)

    assert len([hit for hit in hits if "text layer about hostel fees" in hit.text]) == 1
    assert {url for url in thin if any(url in hit.text for hit in hits)} == set(thin)
    assert len(hits) == 3


async def test_a_page_under_two_spellings_of_its_address_is_stored_once(world: World) -> None:
    urls = [
        world.site.put(path, page(paragraph("physics"), "Physics"))
        for path in ("/a/Faculty/", "/a/faculty", "/a/faculty%2F", "/a/staff/")
    ]
    world.map(*urls)
    assert (await run(world)).scraped == 2
    assert [p.url for p in await world.rows(SitePage)] == [urls[0], urls[3]]

    world.map(*reversed(urls))  # a later crawl lists them in another order
    assert (await run(world)).scraped == 0
    assert len(await world.rows(SitePage)) == 2


async def test_the_link_to_edit_a_page_is_not_stored(world: World) -> None:
    link = "<a href='/a/+login'>Faculty Login to Edit</a>"
    world.map(world.site.put("/a/", page(paragraph("physics") + link)))
    await run(world)
    assert not [c for c in await world.rows(Chunk) if "Login" in c.content]


async def test_a_word_file_sent_as_a_page_is_not_stored(world: World) -> None:
    word = b"PK\x03\x04\x14\x00\x06\x00" + b"\x00\xff[Content_Types].xml" * 40
    world.map(world.site.put("/home/syllabus.pdf", word, "text/html"))
    assert await run(world) == summary(failed=1)
    assert await world.rows(SitePage) == []
