# ruff: noqa: DTZ001 - stored times are naive UTC
"""The switch from the earlier backend, on a real pool: its tables with rows and vectors are
migrated, refreshed, embedded again and searched.

The migrations commit, so this uses a new database on a private server (see conftest.py).
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from ingest_fakes import World, geese_hash, geese_html, page, paragraph
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from test_models import EARLIER_DDL, run, upgrade

from lynxlib.crawl import CrawlResult, read_sitemap
from lynxlib.db import Database
from lynxlib.db.settings import DbSettings
from lynxlib.llm.fake import hashed_embedding
from lynxlib.retrieval.models import Chunk
from nitt import operations
from nitt.models import Notice, NoticeVersion, SitePage

EARLIER_CHUNKS = (
    """CREATE TABLE chunk (
        id SERIAL NOT NULL,
        source VARCHAR NOT NULL,
        item_id INTEGER NOT NULL,
        chunk_index INTEGER NOT NULL,
        content VARCHAR NOT NULL,
        headings VARCHAR NOT NULL,
        tokens INTEGER,
        embedding VECTOR(768) NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_chunk UNIQUE (source, item_id, chunk_index)
    )""",
    "CREATE INDEX chunk_embedding_idx ON chunk USING hnsw (embedding vector_cosine_ops)",
    "ALTER TABLE chunk ENABLE ROW LEVEL SECURITY",
)
OLD_NOTICE = "Notice: Old fees\nthe fees of last year"
OLD_HOSTEL = "Hostels\nthe rooms of the hostels"
OLD_LIBRARY = "Library\nthe hours of the library before they changed"


@pytest.fixture
async def pooled(fresh_url: str) -> AsyncIterator[Database]:
    database = Database.from_settings(DbSettings(_env_file=None), url=fresh_url)
    yield database
    await database.dispose()


async def put_earlier_rows(conn: AsyncConnection, world: World) -> None:
    """A notice and a page that are still the same, and a page that has changed since."""
    fees = page(paragraph("the fees"), "Old fees")
    notice = world.site.put("/n/fees", fees)
    hostel_html = page(paragraph("the hostels"), "Hostels")
    hostel = world.site.put("/home/hostel/", hostel_html)
    library = world.site.put("/home/library/", page(paragraph("the new hours"), "Library"))

    hash_ = geese_hash(geese_html(fees, notice))
    await conn.execute(
        text(
            "INSERT INTO notice (canonical_url, title, current_hash, version_count,"
            " first_seen_at, last_checked_at) VALUES (:url, 'Old fees', :hash, 1, now(), now())"
        ),
        {"url": notice, "hash": hash_},
    )
    await conn.execute(
        text(
            "INSERT INTO noticeversion (notice_id, version_no, content_hash, raw_snapshot_key,"
            " text, created_at) VALUES (1, 1, :hash, 'notices/old.html', 'fees', now())"
        ),
        {"hash": hash_},
    )
    for url, title, page_hash in (
        (hostel, "Hostels", geese_hash(geese_html(hostel_html, hostel))),
        (library, "Library", hashlib.sha256(b"what it said before").hexdigest()),
    ):
        await conn.execute(
            text(
                "INSERT INTO sitepage (url, title, content_type, snapshot_key, content_hash,"
                " last_scraped_at) VALUES (:url, :title, 'html', 'pages/old.html', :hash, now())"
            ),
            {"url": url, "title": title, "hash": page_hash},
        )
    for source, item_id, content in (
        ("notices", 1, OLD_NOTICE),
        ("site_pages", 1, OLD_HOSTEL),
        ("site_pages", 2, OLD_LIBRARY),
    ):
        # The vector that the fake model gives these words: it would be found if it were searched.
        await conn.execute(
            text(
                "INSERT INTO chunk (source, item_id, chunk_index, content, headings, embedding)"
                " VALUES (:source, :item, 0, :content, '', CAST(:vector AS vector))"
            ),
            {
                "source": source,
                "item": item_id,
                "content": content,
                "vector": str(hashed_embedding(content, 768)),
            },
        )
    new = world.site.put("/n/exams", page(paragraph("the examinations"), "Exams"))
    world.site.notices(notice, new)
    world.map(hostel, library)


async def test_an_earlier_database_is_migrated_refreshed_embedded_again_and_searched(
    fresh_url: str,
    fresh: AsyncConnection,
    pooled: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(pooled, tmp_path)

    async def crawl_site(*args: object, **kw: object) -> CrawlResult:
        return CrawlResult(pages=read_sitemap(world.sitemap), new=0)  # no new pages

    monkeypatch.setattr(operations, "crawl_site", crawl_site)
    await run(fresh, EARLIER_DDL + EARLIER_CHUNKS)
    await put_earlier_rows(fresh, world)

    await asyncio.wait_for(upgrade(fresh_url), 120)
    nitt = world.nitt()
    done = await operations.refresh(nitt)

    assert (done.notices.new, done.notices.unchanged, done.notices.failed) == (1, 1, 0)
    assert (done.pages.scraped, done.pages.unchanged, done.pages.failed) == (1, 1, 0)

    async def found(words: str) -> bool:
        return words in [hit.text for hit in await nitt.corpus.search(words)]

    embedded = list(world.llm.embedded)  # before any search, whose query is embedded too
    assert not await found(OLD_NOTICE)
    assert not await found(OLD_HOSTEL)

    calls = len(world.llm.calls)
    assert await operations.reembed(nitt) == 2  # what the refresh did not replace
    embedded += [m.content for call in world.llm.calls[calls:] for m in call.messages]
    assert len(embedded) == len(set(embedded)) == 4

    assert await found(OLD_NOTICE)
    assert await found(OLD_HOSTEL)
    assert not await found(OLD_LIBRARY)  # replaced with its page

    notices = await world.rows(Notice)
    assert [(n.id, n.title) for n in notices] == [(1, "Old fees"), (2, "Exams")]
    assert [(v.notice_id, v.version_no) for v in await world.rows(NoticeVersion)] == [
        (1, 1),
        (2, 1),
    ]
    assert [p.id for p in await world.rows(SitePage)] == [1, 2]
    chunks = await world.rows(Chunk)
    assert {(c.id, c.content) for c in chunks} >= {(1, OLD_NOTICE), (2, OLD_HOSTEL)}
    assert len(chunks) == 4
    assert all(c.embedded_with == world.llm.embed_id for c in chunks)

    calls = len(world.llm.calls)
    await operations.refresh(nitt)
    assert await operations.reembed(nitt) == 0
    assert len(world.llm.calls) == calls

    assert pooled.engine is not None
    assert pooled.engine.sync_engine.pool.checkedout() == 0  # type: ignore[attr-defined]
