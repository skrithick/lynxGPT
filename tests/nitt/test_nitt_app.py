"""The object that the NITT app's operations take."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings, build_deps
from lynxlib.documents import Converter
from lynxlib.fetch import Fetcher, FetchError, is_allowed_host
from lynxlib.llm.fake import FakeLLM
from lynxlib.storage import FileStore
from nitt.app import Nitt, build_nitt
from nitt.models import Notice, SitePage
from nitt.rules import RULES, SITE_DOMAINS
from nitt.settings import NittSettings

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)
# Nothing listens there, so anything that tried to connect would fail.
UNREACHABLE = "postgresql+asyncpg://nobody:x@127.0.0.1:1/none"


def test_the_sitemap_stays_where_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    assert NittSettings().nitt_sitemap_path == Path("data/sitemap.json")
    monkeypatch.setenv("NITT_SITEMAP_PATH", "elsewhere.json")
    assert NittSettings().nitt_sitemap_path == Path("elsewhere.json")


async def test_building_it_connects_to_nothing() -> None:
    async with build_deps(Settings(database_url=UNREACHABLE)) as deps:
        app = Nitt(deps)
        assert app.deps is deps
        assert app.settings == NittSettings()
        assert isinstance(app.store, FileStore)
        assert app.corpus.name == "nitt"


async def test_it_can_have_a_database_of_its_own() -> None:
    own = "postgres://nobody:hunter2@127.0.0.1:1/own?sslmode=require"
    async with build_deps(Settings(database_url=UNREACHABLE)) as deps:
        assert build_nitt(deps).deps is deps
        settings = NittSettings(nitt_database_url=own)
        assert "hunter2" not in repr(settings)
        nitt = build_nitt(deps, settings)
        assert nitt.deps.db.engine is not None
        assert nitt.deps.db.engine.url.database == "own"
        assert nitt.corpus.db is nitt.deps.db
        # The rest is shared, and the server's own database is what it was.
        assert (nitt.deps.llm, nitt.deps.cache) == (deps.llm, deps.cache)
        assert deps.db.engine is not None
        assert deps.db.engine.url.database == "none"
        await nitt.deps.db.dispose()


async def test_the_default_fetcher_stays_on_the_institute_domain() -> None:
    async with build_deps(Settings(database_url=UNREACHABLE)) as deps:
        app = Nitt(deps)
        with app.fetcher() as fetcher, app.fetcher() as another:
            assert isinstance(fetcher, Fetcher)
            assert fetcher is not another
            assert (fetcher._per_host, fetcher._delay) == (6, 0.1)
            for url in ("https://example.org/", "https://nitt.edu.example.org/a.pdf"):
                with pytest.raises(FetchError, match="domain not allowed"):
                    fetcher.get(url)
            # Asked of the fetcher's own list: a request that is let through would need a network.
            assert fetcher._allowed == list(SITE_DOMAINS)
            for host in ("www.nitt.edu", "nitt.edu", "library.nitt.edu"):
                assert is_allowed_host(f"https://{host}/a.pdf", fetcher._allowed), host
        assert RULES.allowed_domains == ("www.nitt.edu",)  # the crawl stays narrower
        first, second = app.converter(), app.converter()
        assert isinstance(first, Converter)
        assert first is not second
        await first.aclose()
        await second.aclose()


async def test_tests_can_pass_their_own_parts() -> None:
    async with build_deps(Settings(database_url=UNREACHABLE)) as deps:
        settings = NittSettings(nitt_sitemap_path=Path("x.json"))
        store = FileStore(deps.settings, client=object())
        fetcher = Fetcher(deps.settings)
        converter = Converter(deps.settings)
        app = Nitt(
            deps, settings, store=store, fetcher=lambda: fetcher, converter=lambda: converter
        )
        assert (app.settings, app.store) == (settings, store)
        assert app.fetcher() is fetcher
        assert app.converter() is converter
        fetcher.close()
        await converter.aclose()


async def test_the_corpus_covers_notices_and_site_pages(db: Database) -> None:
    settings = Settings()
    deps = Deps(settings, db, Cache.disabled(), FakeLLM(), FixedClock(NOW))
    app = Nitt(deps)
    now = NOW.replace(tzinfo=None)
    async with db.session() as s:
        notice = Notice(
            canonical_url="https://www.nitt.edu/n/1", title="Fees", current_hash="h",
            first_seen_at=now, last_checked_at=now,
        )  # fmt: skip
        page = SitePage(
            url="https://www.nitt.edu/p/1", title="Hostels", content_type="html",
            snapshot_key="pages/1.html", last_scraped_at=now,
        )  # fmt: skip
        s.add_all([notice, page])
        await s.flush()
        assert (notice.version_count, page.content_hash) == (1, "")
        for source, item_id in (("notices", notice.id), ("site_pages", page.id)):
            chunks = await app.corpus.embed("T", "the same words")
            await app.corpus.replace(s, source, item_id, chunks)
        await s.commit()
    hits = await app.corpus.search("T\nthe same words")
    assert {(h.source, h.title, h.url) for h in hits} == {
        ("notices", "Fees", "https://www.nitt.edu/n/1"),
        ("site_pages", "Hostels", "https://www.nitt.edu/p/1"),
    }
