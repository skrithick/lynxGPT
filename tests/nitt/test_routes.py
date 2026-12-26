"""The NITT app's routes, and the server that mounts them."""

from __future__ import annotations

import importlib
import logging
import runpy
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from botocore.exceptions import ClientError
from ingest_fakes import World, page, paragraph
from pydantic import SecretStr
from sqlalchemy import text
from test_answers import (
    FEES,
    NOW,
    QUESTION,
    add_notice,
    add_page,
    ask,
    client_of,
    generations,
    nitt_of,
    stored,
)
from test_operations import Files

from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import LLM_UNAVAILABLE, LLMQuotaError
from lynxlib.core.log import JsonFormatter
from lynxlib.crawl import CrawlResult, read_sitemap
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.storage import FileStore
from nitt import operations
from nitt.app import Nitt
from nitt.ingest import IngestSummary, SiteIngestSummary
from nitt.models import NoticeVersion
from nitt.routes import BODY_BYTES, DAY_USED_UP
from nitt.settings import NittSettings

ROOT = Path(__file__).resolve().parents[2]


async def get(nitt: Nitt, path: str) -> Any:
    async with client_of(nitt) as client:
        return await client.get(path)


async def test_notices_are_listed_newest_first(db: Database) -> None:
    nitt = nitt_of(db, FakeLLM())
    await add_notice(nitt, 1, "Old", "a", published=stored(11, 1))
    await add_notice(nitt, 2, "Undated, seen first", "b", seen=stored(12, 1))
    await add_notice(nitt, 3, "New", "c", published=stored(12, 1))
    await add_notice(nitt, 4, "Undated, seen last", "d", seen=stored(12, 2))
    reply = await get(nitt, "/notices")
    assert [n["title"] for n in reply.json()] == [
        "New",
        "Old",
        "Undated, seen last",
        "Undated, seen first",
    ]


async def test_a_notice_has_its_versions_oldest_first(db: Database) -> None:
    nitt = nitt_of(db, FakeLLM())
    notice_id = await add_notice(nitt, 1, "Fees", FEES, published=stored(12, 5))
    async with db.session() as s:
        for number in (2, 1):
            s.add(
                NoticeVersion(
                    notice_id=notice_id,
                    version_no=number,
                    content_hash=f"h{number}",
                    raw_snapshot_key=f"notices/{number}.html",
                    text=f"text {number}",
                    created_at=stored(12, number),
                )
            )
        await s.commit()
    notice = {
        "id": notice_id,
        "canonical_url": "https://www.nitt.edu/n/1",
        "title": "Fees",
        "published_at": "2026-12-05T00:00:00",
        "current_hash": "h1",
        "version_count": 1,
        "first_seen_at": "2026-12-01T00:00:00",
        "last_checked_at": "2026-12-01T00:00:00",
    }
    assert (await get(nitt, "/notices")).json() == [notice]
    detail = (await get(nitt, f"/notices/{notice_id}")).json()
    assert detail["notice"] == notice
    assert [v["version_no"] for v in detail["versions"]] == [1, 2]
    assert detail["versions"][0] == {
        "id": detail["versions"][0]["id"],
        "notice_id": notice_id,
        "version_no": 1,
        "content_hash": "h1",
        "raw_snapshot_key": "notices/1.html",
        "text": "text 1",
        "created_at": "2026-12-01T00:00:00",
    }


async def test_pages_are_listed_newest_first_and_read_one_by_one(db: Database) -> None:
    nitt = nitt_of(db, FakeLLM())
    first = await add_page(nitt, 1, "Hostels", "a")
    second = await add_page(nitt, 2, "Library", "b")
    listed = (await get(nitt, "/pages")).json()
    assert [p["id"] for p in listed] == [second, first]  # scraped together: the later one first
    page = {
        "id": first,
        "url": "https://www.nitt.edu/p/1",
        "title": "Hostels",
        "content_type": "html",
        "snapshot_key": "pages/1.html",
        "content_hash": "",
        "last_scraped_at": "2026-12-01T00:00:00",
    }
    assert listed[1] == page
    assert (await get(nitt, f"/pages/{first}")).json() == page


@pytest.mark.parametrize(
    ("path", "message"), [("/notices", "Notice not found"), ("/pages", "Page not found")]
)
@pytest.mark.parametrize("item_id", [0, 2**31, -(2**63)])
async def test_a_missing_item_is_404(db: Database, path: str, message: str, item_id: int) -> None:
    reply = await get(nitt_of(db, FakeLLM()), f"{path}/{item_id}")
    assert reply.status_code == 404
    assert reply.json() == {"error": {"code": "not_found", "message": message}}


@pytest.mark.parametrize(
    ("question", "status"),
    [("", 422), ("   \n ", 400), ("x" * 1001, 422), ("x" * 1000, 200)],
    ids=["empty", "spaces", "too long", "longest"],
)
async def test_a_question_has_1_to_1000_characters(
    db: Database, question: str, status: int
) -> None:
    llm = FakeLLM()
    reply = await ask(nitt_of(db, llm), question)  # nothing stored: no model call
    assert reply.status_code == status
    if status == 400:
        assert reply.json()["error"]["message"] == "the question is empty"
    if status != 200:
        assert llm.calls == []


async def test_a_body_without_a_question_is_422(db: Database) -> None:
    async with client_of(nitt_of(db, FakeLLM())) as client:
        assert (await client.post("/query", json={"nope": 1})).status_code == 422


async def test_a_long_chat_never_fails_and_only_the_last_turns_are_read(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    history = [
        {"question": f"question number {n} " + "q" * 100, "answer": "word " * 800 + "[1]"}
        for n in range(50)
    ]
    llm.push("Friday [1].")
    reply = await ask(nitt, QUESTION, history)
    assert reply.status_code == 200
    prompt = generations(llm)[0].messages[1].content
    assert "question number 44" in prompt
    assert "question number 43" not in prompt


@pytest.mark.parametrize(
    "history",
    [
        None,
        [],
        [{}],
        [{"question": "Who?"}],
        [{"answer": "The dean."}],
        [{"question": None, "answer": None}],
        [{"question": 7, "answer": ["a"], "extra": True}],
        ["not a turn", None, 3],
        [{"wrong": "shape"}] * 3 + [{"question": "q" * 100_000, "answer": "a" * 100_000}],
    ],
)
async def test_an_odd_history_does_not_fail_the_question(db: Database, history: Any) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].", "Friday [1].")  # a rewrite may come first
    async with client_of(nitt) as client:
        reply = await client.post("/query", json={"question": QUESTION, "history": history})
    assert reply.status_code == 200
    assert reply.json()["sources"]


async def test_text_that_cannot_be_encoded_does_not_fail(db: Database) -> None:
    llm = FakeLLM()
    nitt = nitt_of(db, llm)
    await add_notice(nitt, 1, "Fees", FEES)
    llm.push("Friday [1].", "Friday [1].")  # a rewrite may come first
    body = b'{"question": "fees \\ud800 due at the institute this semester?",'
    body += b' "history": [{"question": "\\udfff", "answer": "\\u0000 \\ud800"}]}'
    async with client_of(nitt) as client:
        reply = await client.post(
            "/query", content=body, headers={"Content-Type": "application/json"}
        )
    assert reply.status_code == 200


# --- the admin's routes -----------------------------------------------------------------------

TOKEN = "let-me-in"
GUARDED = {
    "/ingest": "update_notices",
    "/ingest/site": "update_site",
    "/crawl": "crawl",
    "/flush": "flush",
}
OPEN = [
    ("POST", "/query"),
    ("GET", "/notices"),
    ("GET", "/notices/1"),
    ("GET", "/pages"),
    ("GET", "/pages/1"),
]
ANSWERS = {
    "/ingest": IngestSummary(new=1, changed=2, unchanged=3, failed=4),
    "/ingest/site": SiteIngestSummary(scraped=1, unchanged=2, skipped=3, failed=4),
    "/crawl": operations.CrawlSummary(pages_found=5),
    "/flush": operations.FlushSummary(tables_cleared=["notice"], objects_removed=6),
}


async def call(nitt: Nitt, method: str, path: str, token: str | None = TOKEN) -> httpx.Response:
    headers = {} if token is None else {"X-Admin-Token": token}
    body = {"question": QUESTION} if path == "/query" else None
    async with client_of(nitt) as client:
        return await client.request(method, path, headers=headers, json=body)


def unreachable(database: Database, admin_token: str = TOKEN) -> Nitt:
    """An app whose every part refuses to be used, but for the database given."""

    def refuse() -> Any:
        raise AssertionError("opened")

    settings = Settings(admin_token=admin_token)
    deps = Deps(settings, database, Cache.disabled(), FakeLLM(), FixedClock(NOW))
    return Nitt(deps, store=FileStore(settings, client=object()), fetcher=refuse, converter=refuse)


def admin_world(db: Database, tmp_path: Path) -> tuple[World, Nitt]:
    """An app on the ingestion's fakes, with the token set."""
    world = World(db, tmp_path)
    world.bucket = Files()
    nitt = world.nitt()
    nitt.deps.settings = nitt.deps.settings.model_copy(update={"admin_token": SecretStr(TOKEN)})
    return world, nitt


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
    """Stands in for the four operations, noting which ran and with what."""
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    for path, name in GUARDED.items():

        async def operation(*args: Any, _name: str = name, _path: str = path, **kwargs: Any) -> Any:
            calls.append((_name, args, kwargs))
            return ANSWERS[_path]

        monkeypatch.setattr(operations, name, operation)
    return calls


@pytest.mark.parametrize("path", GUARDED)
@pytest.mark.parametrize(
    ("configured", "sent", "status"),
    [("", None, 403), ("", TOKEN, 403), (TOKEN, None, 401), (TOKEN, "wrong", 401)],
    ids=["off", "off, with a token", "no token", "wrong token"],
)
async def test_a_refused_call_runs_and_opens_nothing(
    ran: list[Any], path: str, configured: str, sent: str | None, status: int
) -> None:
    nitt = unreachable(Database.unconfigured(), configured)
    reply = await call(nitt, "POST", path, sent)
    assert reply.status_code == status
    assert ran == []


@pytest.mark.parametrize("path", GUARDED)
async def test_the_token_runs_the_operation_and_returns_its_summary(
    ran: list[Any], path: str
) -> None:
    nitt = unreachable(Database.unconfigured())
    reply = await call(nitt, "POST", path)
    assert reply.status_code == 200
    assert reply.json() == ANSWERS[path].model_dump()
    assert ran == [(GUARDED[path], (nitt,), {})]


@pytest.mark.parametrize("path", GUARDED)
async def test_an_update_started_during_another_is_409(
    db: Database, tmp_path: Path, path: str
) -> None:
    world, nitt = admin_world(db, tmp_path)
    async with db.exclusive(operations.LOCK):
        reply = await call(nitt, "POST", path)
    assert reply.status_code == 409
    assert reply.json() == {
        "error": {"code": "conflict", "message": "NITT update is already running"}
    }
    assert world.site.asked == []


async def test_the_routes_update_and_flush_what_the_open_ones_show(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def crawl_site(*args: Any, **kwargs: Any) -> CrawlResult:
        return CrawlResult(pages=read_sitemap(nitt.settings.nitt_sitemap_path), new=0)

    monkeypatch.setattr(operations, "crawl_site", crawl_site)
    world, nitt = admin_world(db, tmp_path)
    world.site.notices(world.site.put("/n/exam", page(paragraph("the examinations"), "Exams")))
    world.map(world.site.put("/home/hostel/", page(paragraph("the hostels"), "Hostels")))

    assert (await call(nitt, "POST", "/crawl")).json() == {"pages_found": 1}
    assert (await call(nitt, "POST", "/ingest/site")).json() == {
        "scraped": 1,
        "unchanged": 0,
        "skipped": 0,
        "failed": 0,
    }
    assert (await call(nitt, "POST", "/ingest")).json() == {
        "new": 1,
        "changed": 0,
        "unchanged": 0,
        "failed": 0,
    }
    assert [n["title"] for n in (await call(nitt, "GET", "/notices")).json()] == ["Exams"]
    files = len(world.bucket.objects)

    flushed = (await call(nitt, "POST", "/flush")).json()

    assert set(flushed) == set(operations.FlushSummary.model_fields)
    assert flushed["tables_cleared"] == ["chunk", "noticeversion", "notice", "sitepage"]
    assert (flushed["objects_removed"], flushed["sitemap_reset"]) == (files, True)
    assert flushed["storage_error"] is None
    assert (await call(nitt, "GET", "/notices")).json() == []


async def test_storage_that_is_down_gives_no_provider_text(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, nitt = admin_world(db, tmp_path)
    assert isinstance(world.bucket, Files)
    world.bucket.down = True
    flushed = await call(nitt, "POST", "/flush")
    assert flushed.status_code == 200
    assert flushed.json()["storage_error"].endswith("failed (AccessDenied)")
    assert "PROVIDER-WORDS" not in flushed.text

    def refuse(**kwargs: Any) -> None:
        error = {"Error": {"Code": "AccessDenied", "Message": "PROVIDER-WORDS"}}
        raise ClientError(error, "HeadBucket")

    monkeypatch.setattr(world.bucket, "head_bucket", refuse)
    for path in ("/ingest", "/ingest/site"):
        reply = await call(nitt, "POST", path)
        assert reply.status_code == 502
        assert reply.json()["error"]["code"] == "storage"
        assert "PROVIDER-WORDS" not in reply.text


async def test_a_model_outage_during_an_update_gives_the_fixed_message(
    db: Database, tmp_path: Path
) -> None:
    world, nitt = admin_world(db, tmp_path)
    world.site.notices(world.site.put("/n/exam", page(paragraph("the examinations"), "Exams")))
    world.llm.fail = LLMQuotaError("PROVIDER-WORDS")
    reply = await call(nitt, "POST", "/ingest")
    assert reply.status_code == 429
    assert reply.json() == {"error": {"code": "llm_quota", "message": LLM_UNAVAILABLE}}


INTERNAL = {"error": {"code": "internal", "message": "internal server error"}}
EVERY_ROUTE = [*OPEN, *(("POST", path) for path in GUARDED)]


@pytest.mark.parametrize(("method", "path"), EVERY_ROUTE)
async def test_a_database_that_went_away_shows_no_driver_text(method: str, path: str) -> None:
    url = "postgresql://user:hunter2@127.0.0.1:1/nothing"
    database = Database.from_settings(Settings(database_url=url))
    try:
        reply = await call(unreachable(database), method, path)
    finally:
        await database.dispose()
    assert (reply.status_code, reply.json()) == (500, INTERNAL)


@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/notices"), ("GET", "/notices/1"), ("POST", "/flush")]
)
async def test_a_failed_statement_shows_no_sql(db: Database, method: str, path: str) -> None:
    async with db.session() as s:
        await s.execute(text("ALTER TABLE notice RENAME TO moved"))  # rolled back with the test
        await s.commit()
    reply = await call(unreachable(db), method, path)
    assert (reply.status_code, reply.json()) == (500, INTERNAL)


@pytest.mark.parametrize(("method", "path"), OPEN)
async def test_anyone_is_not_told_which_setting_is_missing(
    caplog: pytest.LogCaptureFixture, method: str, path: str
) -> None:
    with caplog.at_level(logging.WARNING, logger="lynx"):
        reply = await call(unreachable(Database.unconfigured()), method, path, None)
    assert reply.status_code == 503
    assert reply.json() == {
        "error": {
            "code": "config",
            "message": "This is unavailable at the moment; try again later",
        }
    }
    assert any("DATABASE_URL" in JsonFormatter().format(r) for r in caplog.records)


@pytest.mark.parametrize("path", GUARDED)
async def test_the_admin_is_told_which_setting_is_missing(path: str) -> None:
    reply = await call(unreachable(Database.unconfigured()), "POST", path)
    assert reply.status_code == 503
    assert "DATABASE_URL" in reply.json()["error"]["message"]


def withheld(caplog: pytest.LogCaptureFixture) -> str:
    """What the route logged of an error whose words it did not send."""
    records = [r for r in caplog.records if r.__dict__["lynx"][1] == "api.error_withheld"]
    return " ".join(JsonFormatter().format(r) for r in records)


async def test_a_list_that_cannot_be_reached_shows_no_system_text(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world, nitt = admin_world(db, tmp_path)

    def fail(self: object, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[SSL: INJECTED-WORDS] certificate verify failed")

    monkeypatch.setattr(type(world.site), "__call__", fail)

    reply = await call(nitt, "POST", "/ingest")

    assert reply.status_code == 502
    assert reply.json() == {
        "error": {"code": "fetch_unreachable", "message": "The institute's site could not be read"}
    }
    assert "INJECTED-WORDS" in withheld(caplog)


@pytest.mark.parametrize(
    "child",
    [
        "print('File /srv/app/INJECTED-WORDS.py, line 3', file=sys.stderr); sys.exit(1)",
        "import json; reply = {'error': 'OSError(INJECTED-WORDS)'};"
        " print('LYNX_CRAWL_RESULT ' + json.dumps(reply)); sys.exit(1)",
    ],
    ids=["its last line", "its reply"],
)
async def test_a_crawl_that_fails_shows_no_process_text(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    child: str,
) -> None:
    _, nitt = admin_world(db, tmp_path)

    def start() -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-c", f"import sys; sys.stdin.read(); {child}"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )

    monkeypatch.setattr("lynxlib.crawl.run._start", start)

    reply = await call(nitt, "POST", "/crawl")

    assert reply.status_code == 502
    assert reply.json() == {
        "error": {"code": "crawl", "message": "The crawl failed; see the server's log"}
    }
    assert "INJECTED-WORDS" in withheld(caplog)


@pytest.mark.parametrize("path", ["/ingest", "/ingest/site"])
async def test_a_database_lost_during_an_ingest_gives_the_fixed_message(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    world, nitt = admin_world(db, tmp_path)
    world.site.notices(world.site.put("/n/exam", page(paragraph("the examinations"), "Exams")))
    world.map(world.site.put("/home/hostel/", page(paragraph("the hostels"), "Hostels")))
    lost: list[bool] = []

    def lose() -> None:  # at the first embedding, so with the lock taken and the run under way
        lost.append(True)
        world.lose_database(monkeypatch)

    world.llm.on_call = lose

    reply = await call(nitt, "POST", path)

    assert lost
    assert reply.status_code == 503
    assert reply.json() == {
        "error": {
            "code": "unavailable",
            "message": "The database is unavailable; the run was stopped",
        }
    }


async def test_a_database_lost_during_a_flush_shows_no_driver_text(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, nitt = admin_world(db, tmp_path)
    exclusive = db.exclusive

    @asynccontextmanager
    async def lose_after(name: str) -> AsyncIterator[None]:
        async with exclusive(name):
            world.lose_database(monkeypatch)
            yield

    monkeypatch.setattr(db, "exclusive", lose_after)

    reply = await call(nitt, "POST", "/flush")

    assert (reply.status_code, reply.json()) == (500, INTERNAL)


async def test_the_schema_has_the_earlier_backend_s_summaries() -> None:
    async with client_of(unreachable(Database.unconfigured())) as client:
        schema = (await client.get("http://test/api/openapi.json")).json()
    fields = {
        "/ingest": {"new", "changed", "unchanged", "failed"},
        "/ingest/site": {"scraped", "unchanged", "skipped", "failed"},
        "/crawl": {"pages_found"},
        "/flush": {"tables_cleared", "objects_removed", "storage_error", "sitemap_reset"},
    }
    for path, expected in fields.items():
        route = schema["paths"][f"/api/nitt{path}"]["post"]
        assert "requestBody" not in route
        assert [p["name"] for p in route["parameters"]] == ["x-admin-token"]
        ref = route["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        assert expected <= set(schema["components"]["schemas"][ref.rsplit("/", 1)[1]]["properties"])


# --- server.py ------------------------------------------------------------------------------


async def test_the_server_imports_without_a_database_or_a_key() -> None:
    sys.modules.pop("server", None)
    server = importlib.import_module("server")
    try:
        deps = server.app.state.deps
        assert deps.settings.database_url == ""
        assert deps.settings.llm_api_keys == []
        assert deps.settings.auth_email_domains == ["nitt.edu"]
        paths = server.app.openapi()["paths"]
        others = ("/api/auth/", "/api/jobs")
        assert {(p, *methods) for p, methods in paths.items() if not p.startswith(others)} == {
            ("/api/health", "get"),
            ("/api/nitt/query", "post"),
            ("/api/nitt/query/stream", "post"),
            ("/api/nitt/query/summary", "post"),
            ("/api/nitt/notices", "get"),
            ("/api/nitt/notices/{notice_id}", "get"),
            ("/api/nitt/pages", "get"),
            ("/api/nitt/pages/{page_id}", "get"),
            ("/api/nitt/ingest", "post"),
            ("/api/nitt/ingest/site", "post"),
            ("/api/nitt/crawl", "post"),
            ("/api/nitt/flush", "post"),
            ("/api/notifications", "get"),
            ("/api/notifications/read", "post"),
            ("/api/notifications/read-all", "post"),
        }
    finally:
        await server.app.state.deps.aclose()
        sys.modules.pop("server", None)


def test_running_the_file_serves_on_this_machine_only(monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: served.append((app, options)))
    module = runpy.run_path(str(ROOT / "server.py"), run_name="__main__")
    assert served == [
        (
            module["app"],
            {"host": "127.0.0.1", "port": 8000, "proxy_headers": False, "log_config": None},
        )
    ]


# --- limits on questions --------------------------------------------------------------------


def limited(nitt: Nitt, monkeypatch: pytest.MonkeyPatch, **limits: int) -> Nitt:
    """`nitt` with these limits, at a time that stands still, so that no window ends midway."""
    monkeypatch.setattr("lynxlib.cache.cache.time", SimpleNamespace(time=NOW.timestamp))
    return Nitt(nitt.deps, NittSettings(**limits))


async def test_a_caller_may_ask_so_many_questions_a_minute(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = FakeLLM()
    plain = nitt_of(db, llm, trust_proxy_headers=True)
    nitt = limited(plain, monkeypatch, nitt_questions_per_minute=2)
    async with client_of(nitt) as client:

        async def status(ip: str) -> int:
            reply = await client.post(
                "/query", json={"question": QUESTION}, headers={"X-Forwarded-For": ip}
            )
            return int(reply.status_code)

        assert [await status("203.0.113.1") for _ in range(3)] == [200, 200, 429]
        assert await status("203.0.113.2") == 200  # somebody else is not held up
        made = len(llm.calls)
        refused = await client.post(
            "/query", json={"question": "New?"}, headers={"X-Forwarded-For": "203.0.113.1"}
        )
        assert len(llm.calls) == made
        assert (await client.get("/notices")).status_code == 200
    assert refused.json()["error"]["code"] == "rate_limited"
    assert int(refused.headers["retry-after"]) == 60


async def test_all_callers_together_may_ask_so_many_questions_a_day(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = nitt_of(db, FakeLLM(), trust_proxy_headers=True)
    nitt = limited(plain, monkeypatch, nitt_questions_per_minute=1, nitt_questions_per_day=2)
    async with client_of(nitt) as client:

        async def ask_from(ip: str) -> httpx.Response:
            return await client.post(
                "/query", json={"question": QUESTION}, headers={"X-Forwarded-For": ip}
            )

        assert (await ask_from("203.0.113.1")).status_code == 200
        # Refused for its own limit, so it does not use up what is left for the others.
        assert (await ask_from("203.0.113.1")).status_code == 429
        assert (await ask_from("203.0.113.2")).status_code == 200
        refused = await ask_from("203.0.113.3")
    assert refused.status_code == 429
    assert refused.json()["error"] == {"code": "rate_limited", "message": DAY_USED_UP}
    assert int(refused.headers["retry-after"]) == 18 * 3600  # from 06:00 to midnight, UTC


async def test_limits_of_zero_are_off(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    nitt = limited(
        nitt_of(db, FakeLLM()), monkeypatch, nitt_questions_per_minute=0, nitt_questions_per_day=0
    )
    async with client_of(nitt) as client:
        for _ in range(40):
            assert (await client.post("/query", json={"question": QUESTION})).status_code == 200


async def test_the_limits_are_on_unless_set_otherwise() -> None:
    fields = NittSettings.model_fields
    assert fields["nitt_questions_per_minute"].default == 30
    assert fields["nitt_questions_per_day"].default == 5_000


async def test_a_huge_body_is_refused(db: Database) -> None:
    llm = FakeLLM()
    history = [{"question": "q", "answer": "a" * BODY_BYTES}]
    reply = await ask(nitt_of(db, llm), QUESTION, history)
    assert reply.status_code == 413
    assert reply.json()["error"]["code"] == "too_large"
    assert llm.calls == []
