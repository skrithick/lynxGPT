"""The NITT app's open routes, and the server that mounts them."""

from __future__ import annotations

import importlib
import runpy
import sys
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from test_answers import (
    FEES,
    QUESTION,
    add_notice,
    add_page,
    ask,
    client_of,
    generations,
    nitt_of,
    stored,
)

from lynxlib.db import Database
from lynxlib.llm.fake import FakeLLM
from nitt.app import Nitt
from nitt.models import NoticeVersion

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
    assert "question number 47" in prompt
    assert "question number 46" not in prompt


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


# --- server.py ------------------------------------------------------------------------------


async def test_the_server_imports_without_a_database_or_a_key() -> None:
    sys.modules.pop("server", None)
    server = importlib.import_module("server")
    try:
        deps = server.app.state.deps
        assert deps.settings.database_url == ""
        assert deps.settings.llm_api_keys == []
        paths = server.app.openapi()["paths"]
        assert {(path, *methods) for path, methods in paths.items()} == {
            ("/api/health", "get"),
            ("/api/nitt/query", "post"),
            ("/api/nitt/notices", "get"),
            ("/api/nitt/notices/{notice_id}", "get"),
            ("/api/nitt/pages", "get"),
            ("/api/nitt/pages/{page_id}", "get"),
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
