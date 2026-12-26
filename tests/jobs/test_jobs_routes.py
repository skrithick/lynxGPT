"""The app over HTTP: who may call it, the names of docs/jobs-api.md, and the index behind it."""

from __future__ import annotations

import asyncio
import importlib
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import insert

from jobs import operations
from jobs.app import Jobs
from jobs.index import sync_index
from jobs.models import Job, JobChange, JobLabel, JobSite, JobText
from jobs.routes import router
from jobs.settings import JobSettings
from lynxlib.accounts.routes import router as accounts_router
from lynxlib.cache import Cache
from lynxlib.core.clock import SystemClock
from lynxlib.core.errors import ServiceUnavailable
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.registry.models import Site
from lynxlib.review.models import ReviewItem
from lynxlib.scripts.models import ScrapeRun, ScraperVersion
from lynxlib.web.app import create_app

NOW = datetime.now(UTC)
ADMIN = {"X-Admin-Token": "s3cret"}
UNREACHABLE = "postgresql://user:hunter2@127.0.0.1:1/nothing"
ITEM = {
    *("id", "title", "company", "location", "job_type", "salary_text", "salary_min", "salary_max"),
    *(
        "salary_currency",
        "salary_period",
        "posted_at",
        "posted_or_older",
        "remote",
        "country",
        "url",
    ),
    *("first_seen_at", "is_active", "site", "cities", "work_mode", "category", "experience_min"),
    *("experience_max", "skills", "summary", "fresher", "closes_on", "industry"),
}


def job(id_: str, title: str, **values: Any) -> dict[str, Any]:
    row = {"id": id_, "title": title, "site_id": 1, "company": "Acme", "location": "Pune"}
    times = {"first_seen_at": NOW, "last_seen_at": NOW, "updated_at": NOW}
    return {**row, "url": f"https://acme.test/{id_}", "content_hash": id_, **times, **values}


def app_of(db: Database, folder: Path, **settings: Any) -> Jobs:
    given = {"jobs_index_path": folder / "index.sqlite", "jobs_index_sync_s": 0, **settings}
    own = JobSettings(_env_file=None, **given)
    shared = Settings(
        _env_file=None,
        scrypt_n=2**10,
        rate_auth_window_s=10**9,
        admin_token=SecretStr(ADMIN["X-Admin-Token"]),
    )
    return Jobs(Deps(shared, db, Cache.from_settings(shared), FakeLLM(), SystemClock()), own)


@asynccontextmanager
async def serve(jobs: Jobs, *, sign_in: bool = True) -> AsyncIterator[httpx.AsyncClient]:
    # Before the requests: the test's database is one connection, which nobody can share.
    await sync_index(jobs.deps.db, jobs.settings, jobs.deps.clock)
    app = create_app(jobs.deps, mounts=[("jobs", router(jobs)), ("auth", accounts_router())])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test/api") as client,
    ):
        if sign_in:
            person = {"email": "me@example.com", "password": "correct horse"}
            token = (await client.post("/auth/register", json=person)).json()["token"]
            client.headers["Authorization"] = f"Bearer {token}"
        yield client


@pytest.fixture
async def filled(db: Database) -> Database:
    texts = {"hash": "t1", "body": "## Role\n\nWork.", "state": "done", "formatted_at": NOW}
    rows = [
        insert(Site).values(
            id=1, slug="acme", name="Acme", url="https://acme.test", status="active"
        ),
        insert(Site).values(id=2, slug="odd", name="Odd", url="https://odd.test", status="active"),
        insert(JobSite).values(site_id=1),
        insert(JobSite).values(site_id=2, note="html: no jobs"),
        insert(ReviewItem).values(
            site_id=2,
            reason_code="unreadable",
            detail="secret detail",
            opened_at=NOW,
            updated_at=NOW,
        ),
        insert(JobLabel).values(
            [
                {"kind": "location", "raw": raw, "answer": {"places": [place]}, "created_at": NOW}
                for raw, place in (
                    ("Pune", ["Pune", "Maharashtra"]),
                    ("Bangalore", ["Bengaluru", "Karnataka"]),
                )
            ]
        ),
        insert(JobText).values(**texts, education="B.Tech", summary="Builds things."),
        insert(Job).values(
            job("a", "Java Developer", text_hash="t1", experience_level="Mid level")
        ),
        insert(Job).values([job(f"n{n}", f"Tester {n}z", location="Bangalore") for n in range(30)]),
        insert(JobChange).values(site_id=1, record_id="a", kind="added", diff={}, created_at=NOW),
        insert(ScraperVersion).values(
            id=1, site_id=1, version=1, status="accepted", strategy="http", source="SCRIPT"
        ),
        insert(ScrapeRun).values(
            site_id=1, scraper_version_id=1, status="succeeded", started_at=NOW, records_total=31
        ),
    ]
    async with db.session() as s, s.begin():
        for row in rows:
            await s.execute(row)
    return db


async def test_every_route_needs_its_token(filled: Database, tmp_path: Path) -> None:
    jobs = app_of(filled, tmp_path)
    async with serve(jobs, sign_in=False) as client:
        paths = (await client.get("/openapi.json")).json()["paths"]
        ours = [(m, p) for p, methods in paths.items() for m in methods if "/api/jobs" in p]
        assert len(ours) == 15
        for method, path in ours:
            url = path.removeprefix("/api").replace("{tracker_id}", "1")
            assert (await client.request(method, url)).status_code == 401, path


async def test_a_user_is_no_operator(filled: Database, tmp_path: Path) -> None:
    async with serve(app_of(filled, tmp_path)) as client:
        assert (await client.get("/jobs/admin/sites")).status_code == 401


async def test_the_list(filled: Database, tmp_path: Path) -> None:
    async with serve(app_of(filled, tmp_path, jobs_max_page_size=25)) as client:
        page = (await client.get("/jobs", params={"q": "java developer"})).json()
        assert list(page) == ["items", "total", "limit", "offset", "took_ms", "corrected", "facets"]
        assert (page["total"], page["limit"], page["offset"]) == (1, 20, 0)
        assert page["items"][0]["id"] == "a"
        assert set(page["items"][0]) == ITEM
        assert page["facets"]["city"] == [["Pune", 1]]
        query = "/jobs?city=Pune&city=Bengaluru&limit=1000&offset=20&skills_all="
        second = (await client.get(query)).json()
        assert (second["total"], len(second["items"]), second["limit"]) == (31, 11, 25)
        assert second["facets"] is None
        for bad in ("limit=0", "sort=best", "min_salary=lots", "job_type=odd", "offset=-1"):
            reply = await client.get(f"/jobs?{bad}")
            assert (reply.status_code, reply.json()["error"]["code"]) == (422, "invalid"), bad


async def test_one_job(filled: Database, tmp_path: Path) -> None:
    async with serve(app_of(filled, tmp_path)) as client:
        found = (await client.get("/jobs/a")).json()
        more = {"description", "education", "experience_level", "changes", "similar"}
        more |= {"degree", "branches", "benefits", "shift", "travel", "relocation", "cgpa_min"}
        more |= {"marks_min", "grad_years", "walk_in", "women", "key_duties", "key_needs"}
        assert set(found) == ITEM | more
        assert (found["description"], found["education"]) == ("## Role\n\nWork.", "B.Tech")
        assert [c["kind"] for c in found["changes"]] == ["added"]
        missing = await client.get("/jobs/nope")
        assert (missing.status_code, missing.json()["error"]["code"]) == (404, "not_found")


async def test_suggestions_and_totals(filled: Database, tmp_path: Path) -> None:
    async with serve(app_of(filled, tmp_path)) as client:
        found = (await client.get("/jobs/suggest?q=ban")).json()
        assert found == {"suggestions": [{"kind": "city", "text": "Bengaluru"}]}
        stats = (await client.get("/jobs/stats")).json()
        assert (stats["jobs"], stats["companies"], stats["added_today"]) == (31, 1, 31)
        assert stats["synced_at"][:10] >= NOW.isoformat()[:10]


async def test_an_unchanged_answer_is_not_sent_again(filled: Database, tmp_path: Path) -> None:
    async with serve(app_of(filled, tmp_path)) as client:
        first = await client.get("/jobs")
        assert first.headers["cache-control"] == "private, max-age=30"
        same = await client.get("/jobs", headers={"If-None-Match": first.headers["etag"]})
        assert (same.status_code, same.content) == (304, b"")


async def test_sites_scrapers_and_changes(filled: Database, tmp_path: Path) -> None:
    async with serve(app_of(filled, tmp_path)) as client:
        reply = await client.get("/jobs/sites")
        assert [(s["slug"], s["active_jobs"], s["needs_review"]) for s in reply.json()] == [
            ("acme", 31, False),
            ("odd", 0, True),
        ]
        assert "secret detail" not in reply.text
        reply = await client.get("/jobs/scrapers")
        [scraper] = reply.json()
        assert (scraper["site"], scraper["last_run_status"]) == ("acme", "succeeded")
        assert "SCRIPT" not in reply.text
        [change] = (await client.get("/jobs/changes?kind=added&site=acme")).json()
        assert (change["job_id"], change["title"]) == ("a", "Java Developer")
        assert (await client.get("/jobs/changes?since=2999-01-01T00:00:00")).json() == []
        for bad in ("kind=odd", "limit=0", "site=%00"):
            assert (await client.get(f"/jobs/changes?{bad}")).status_code == 422


async def test_trackers(filled: Database, tmp_path: Path) -> None:
    async with serve(app_of(filled, tmp_path)) as client:
        assert (await client.post("/jobs/trackers", json={})).status_code == 422
        assert (await client.post("/jobs/trackers", json={"odd": 1})).status_code == 422
        status = (await client.get("/jobs/notifications/status")).json()
        assert (status["enrolled"], status["last_digest"]) == (False, None)
        sent = {
            "company": "Acme, Inc",
            "role_keywords": ["java"],
            "skills": ["SQL"],
            "job_type": "full_time",
            "min_salary": 5,
            "remote": False,
        }
        made = await client.post("/jobs/trackers", json=sent)
        assert made.status_code == 201
        tracker = made.json()
        flags = {"active": True, "email_enabled": True, "inapp_enabled": True}
        rest = {"location": None, "experience_level": None, **flags}
        kept = {"id": tracker["id"], "created_at": tracker["created_at"]}
        assert tracker == {**sent, **rest, **kept}
        assert (await client.get("/jobs/notifications/status")).json()["enrolled"] is True
        path = f"/jobs/trackers/{tracker['id']}"
        changed = await client.patch(path, json={"company": None, "active": False})
        assert changed.json() == {**tracker, "company": None, "active": False}
        assert (await client.get("/jobs/trackers")).json() == [changed.json()]
        assert (await client.patch("/jobs/trackers/0", json={"company": "x"})).status_code == 404
        assert (await client.delete(path)).status_code == 204
        assert (await client.delete(path)).status_code == 404


async def test_the_admin_routes(filled: Database, tmp_path: Path) -> None:
    async with serve(app_of(filled, tmp_path), sign_in=False) as client:
        client.headers.update(ADMIN)
        page = (await client.get("/jobs/admin/sites")).json()
        assert [(i["slug"], i["reason"]) for i in page["items"]] == [("odd", "html: no jobs")]
        assert page["counts"]["waiting"] == 1
        for bad in ({}, {"slugs": ["odd"], "all": True}, {"slugs": []}):
            assert (await client.post("/jobs/admin/sites/claude", json=bad)).status_code == 422
        sent = await client.post("/jobs/admin/sites/claude", json={"all": True})
        assert sent.json() == {"approved": 1}
        gone = await client.post("/jobs/admin/sites/dismiss", json={"slugs": ["odd"]})
        assert gone.json() == {"dismissed": 0}  # it is no longer waiting


async def test_search_works_while_the_database_is_down(filled: Database, tmp_path: Path) -> None:
    before = app_of(filled, tmp_path)
    await sync_index(filled, before.settings, before.deps.clock)
    down = Database.from_settings(Settings(_env_file=None, database_url=UNREACHABLE))
    jobs = app_of(down, tmp_path)
    async with operations.serve(jobs):
        assert operations.search(jobs, "", {}, sort="newest", limit=1, offset=0).total == 31
        assert (await operations.get_job(jobs, "a"))["changes"] == []


async def test_no_index_yet(filled: Database, tmp_path: Path) -> None:
    jobs = app_of(filled, tmp_path)
    async with operations.serve(jobs):
        with pytest.raises(ServiceUnavailable):
            operations.search(jobs, "", {}, sort="newest", limit=1, offset=0)


async def test_the_index_follows_the_database(filled: Database, tmp_path: Path) -> None:
    jobs = app_of(filled, tmp_path, jobs_index_sync_s=0.05)
    async with operations.serve(jobs):
        for _ in range(500):
            if jobs.index.version != "none":
                break
            await asyncio.sleep(0.02)
        assert operations.search(jobs, "", {}, sort="newest", limit=1, offset=0).total == 31


async def test_the_server_has_the_pages_beside_the_api() -> None:
    sys.modules.pop("server", None)
    server = importlib.import_module("server")
    transport = httpx.ASGITransport(app=server.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for path in ("/jobs/", "/jobs/admin/", "/nitt/"):
                page = await client.get(path)
                assert (page.status_code, page.headers["content-type"][:9]) == (200, "text/html")
                assert "default-src 'self'" in page.headers["content-security-policy"]
                for link in re.findall(r'(?:href|src)="([^"#]+)', page.text):
                    found = await client.get(urljoin(path, link), follow_redirects=True)
                    assert found.status_code == 200, (path, link)
            home = await client.get("/")
            assert (home.status_code, home.headers["location"]) == (307, "/jobs/")
            assert (await client.get("/api/jobs")).status_code == 401
    finally:
        await server.app.state.deps.aclose()
        sys.modules.pop("server", None)


async def test_monitoring_hears_of_searches_but_not_what_for(
    filled: Database, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = app_of(filled, tmp_path)
    async with serve(app) as client:
        caplog.set_level("INFO", logger="lynx")
        await client.get("/jobs", params={"q": "java developer", "city": "Pune"})
        lines = [r.lynx[2] for r in caplog.records if r.lynx[1] == "jobs.searched"]
        assert [(f["results"], f["words"], f["filters"]) for f in lines] == [(1, True, 1)]
        assert "java" not in str(lines).lower()


async def test_the_sizes_for_monitoring(filled: Database, tmp_path: Path) -> None:
    jobs = app_of(filled, tmp_path)
    await sync_index(filled, jobs.settings, jobs.deps.clock)
    jobs.index.refresh()
    sizes = await operations.sizes(jobs)
    assert (sizes["jobs"], sizes["companies"]) == (31, 1)
    waiting = await operations.backlog(filled)
    assert waiting["waiting_texts"] == 0 and (waiting["database_mb"] or 0) > 0
