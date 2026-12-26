"""Requests for scripts filed on GitHub, and what comes back."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from fake_github import REPO, FakeGitHub
from lynxlib.agent.handoff import HandoffError, ScriptRepo

PATH = "scripts/shop.py"


async def ask(hub: FakeGitHub, repo: ScriptRepo, title: str = "Script for shop") -> int:
    return await repo.ask(title, "requests/shop-1.md", "Tables \u20b9", PATH)


def opened() -> tuple[FakeGitHub, ScriptRepo]:
    hub = FakeGitHub()
    return hub, ScriptRepo(hub.http(), REPO, "secret")


async def test_a_request_is_a_file_and_an_issue_that_names_it() -> None:
    hub, repo = opened()
    number = await ask(hub, repo)
    assert hub.files == {"requests/shop-1.md": "Tables \u20b9"}
    assert "`requests/shop-1.md`" in hub.issues[number]["body"]
    assert f"`{PATH}`" in hub.issues[number]["body"]
    assert await ask(hub, repo) == number  # not filed twice
    assert await ask(hub, repo, "Another") != number
    answer = await repo.answer(number, await repo.pulls(), PATH, merged_only=False)
    assert (answer.state, answer.title) == ("waiting", "Script for shop")
    assert answer.asked_at == datetime(2026, 12, 23, 5, tzinfo=UTC)


async def test_a_script_counts_at_once_or_once_merged() -> None:
    hub, repo = opened()
    number = await ask(hub, repo)
    pull = hub.pull(number, PATH, "x = 1\n")
    pulls = await repo.pulls()
    assert (await repo.answer(number, pulls, PATH, merged_only=True)).state == "proposed"
    answer = await repo.answer(number, pulls, PATH, merged_only=False)
    assert (answer.state, answer.source) == ("ready", "x = 1\n")
    hub.merge(pull)
    answer = await repo.answer(number, await repo.pulls(), PATH, merged_only=True)
    assert answer.state == "ready"


async def test_only_its_own_pull_request_answers_an_issue() -> None:
    hub, repo = opened()
    number = await ask(hub, repo)
    hub.pull(number, PATH, "evil", repo="stranger/scripts")
    hub.pull(number * 10, PATH, "other")
    answer = await repo.answer(number, await repo.pulls(), PATH, merged_only=False)
    assert answer.state == "waiting"


async def test_why_there_is_no_script() -> None:
    hub, repo = opened()
    said, silent, empty, closed = [await ask(hub, repo, t) for t in "abcd"]
    for number in (said, silent):
        hub.issues[number]["state"] = "closed"
    hub.comments[said] = ["Looking", "Needs a sign-in"]
    hub.pull(empty, PATH, None)
    hub.pull(closed, PATH, "x", state="closed")
    pulls = await repo.pulls()
    notes = []
    for number in (said, silent, empty, closed):
        answer = await repo.answer(number, pulls, PATH, merged_only=False)
        assert answer.state == "refused"
        notes.append(answer.note)
    assert notes[0] == "Needs a sign-in"
    assert [w in n for w, n in zip(("without", "no usable", "closed"), notes[1:], strict=True)]


async def test_each_commit_gets_a_report() -> None:
    hub, repo = opened()
    number = await ask(hub, repo)
    pull = hub.pull(number, PATH, "x")
    assert await repo.reports(number) == set()
    for said in ("bad", "good"):
        await repo.report(number, (await repo.pulls())[0], said)
        hub.push(pull, PATH, "y")
    assert await repo.reports(number) == {f"c{pull}", f"c{pull}x"}
    assert hub.files[f"results/{number}/c{pull}.md"] == "bad"
    assert await repo.reports(number * 10) == set()


@pytest.mark.parametrize(
    ("accept", "draft", "state", "merged"),
    [
        (True, False, "closed", True),
        (True, True, "open", False),
        (False, False, "closed", False),
    ],
)
async def test_the_end(accept: bool, draft: bool, state: str, merged: bool) -> None:
    hub, repo = opened()
    number = await ask(hub, repo)
    pull = hub.pull(number, PATH, "x", draft=draft)
    await repo.finish(number, (await repo.pulls())[0], "Thanks", accept=accept)
    assert hub.comments[number] == ["Thanks"]
    assert hub.issues[number]["state"] == "closed"
    assert (hub.pulls[pull]["state"], bool(hub.pulls[pull]["merged_at"])) == (state, merged)


@pytest.mark.parametrize("status", [401, 404, 500])
async def test_a_refusal_of_github_is_not_an_answer(status: int) -> None:
    hub, repo = opened()
    hub.down = status
    with pytest.raises(HandoffError, match=str(status)) as failed:
        await repo.pulls()
    assert "secret" not in failed.value.message


def test_the_repository_is_a_name_not_a_path() -> None:
    with pytest.raises(HandoffError):
        ScriptRepo(FakeGitHub().http(), "acme/scripts/../../user", "secret")
