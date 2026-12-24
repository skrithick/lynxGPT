"""Scripts run in real child processes against a loopback site, and their supervision."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from script_site import HEAD, ScriptSite, descendants, serve, start_parent, wait_gone, write_script

from lynxlib.core.errors import ConfigError
from lynxlib.scripts import child, executor, tree
from lynxlib.scripts.executor import ExecResult, run_script, run_source
from lynxlib.scripts.settings import ScriptSettings

FAST = ScriptSettings(
    sdk_request_delay_s=0, sdk_retries=0, sdk_timeout_s=5, sdk_private_hosts=["127.0.0.1"]
)


@pytest.fixture(scope="module")
def site() -> Iterator[ScriptSite]:
    with serve() as running:
        yield running


async def run(
    path: Path, url: str = "http://127.0.0.1/", timeout_s: float = 60, mode: str = "headless"
) -> ExecResult:
    return await run_script(
        path,
        site_url=url,
        allowed_domains=["127.0.0.1"],
        mode=mode,
        settings=FAST,
        timeout_s=timeout_s,
    )


async def scrape(folder: Path, body: str, url: str = "http://127.0.0.1/") -> ExecResult:
    return await run(write_script(folder, body), url)


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    """The children `run_script` starts, so a test looks at its own processes only."""
    children: list[subprocess.Popen[bytes]] = []
    real = subprocess.Popen

    class Recorded(real):  # type: ignore[type-arg,valid-type,misc]
        def __init__(self, args: Any, **kwargs: Any) -> None:
            super().__init__(args, **kwargs)
            if "taskkill" not in str(args[0]):
                children.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return children


async def test_an_api_script_that_prints_does_not_corrupt_its_result(
    tmp_path: Path, site: ScriptSite, spawned: list[subprocess.Popen[bytes]]
) -> None:
    body = """
def scrape(ctx):
    print('{"records": [], "error": null}')
    print("noise " * 100_000)
    ctx.log("reading", page=1)

    def page(n):
        data = ctx.http.get_json(ctx.site_url, params={"page": n})
        return [{"title": r["name"], "url": r["link"]} for r in data["results"]]

    return ctx.paginate(page)
"""
    result = await scrape(tmp_path, body, f"{site.url}/api/items")
    assert result.error_kind is None, result.stderr_tail
    assert len(result.records) == 25
    assert result.records[0] == {"title": "Item 1", "url": f"{site.url}/api/items/1"}
    assert result.duration_ms > 0
    assert "reading" in result.stderr_tail
    assert "noise" not in result.stderr_tail
    assert wait_gone([c.pid for c in spawned]) == []


async def test_an_html_script_and_stray_links(tmp_path: Path, site: ScriptSite) -> None:
    body = """
def scrape(ctx):
    def page(n):
        soup = ctx.soup(ctx.http.get(ctx.site_url, params={"page": n}).text)
        return [
            {"title": ctx.clean(a.get_text()), "url": ctx.abs_url(a.get("href"))}
            for a in soup.select("li.card a")
        ]

    def detail(item):
        soup = ctx.soup(ctx.http.get(item["url"]).text)
        return {"company": ctx.clean(soup.select_one(".maker").get_text())}

    stray = [{"title": "Home", "url": "http://elsewhere.invalid/"}]
    return ctx.fetch_details(ctx.paginate(page), detail) + stray
"""
    result = await scrape(tmp_path, body, f"{site.url}/static/items")
    assert result.error_kind is None, result.stderr_tail
    assert len(result.records) == 25
    assert {r["company"] for r in result.records} == {"Static Co"}


def test_many_stray_links_are_kept_for_validation_to_reject() -> None:
    records = [{"url": "http://elsewhere.invalid/"}, {"url": "http://127.0.0.1/a"}, {"url": "x"}]
    assert child.drop_stray_links(records, ["127.0.0.1"]) == records


@pytest.mark.parametrize(
    ("body", "kind", "said"),
    [
        ("def scrape(ctx):\n    return [1 // 0]\n", "script_error", "ZeroDivisionError"),
        ("def scrape(ctx):\n    return {'a': 1}\n", "script_error", "list[dict]"),
        ("def scrape(ctx):\n    return [{(1, 2): 3}]\n", "script_error", "TypeError"),
        ("def scrape(ctx):\n    raise KeyboardInterrupt('x' * 100_000)\n", "script_error", "xxx"),
        ("def scrape(ctx):\n    ctx.http.get(ctx.site_url)\n    return []\n", "blocked", "403"),
        (
            "def scrape(ctx):\n    ctx.http.get('http://127.0.0.1:1/')\n    return []\n",
            "unreachable",
            "127.0.0.1:1",
        ),
    ],
    ids=["raises", "not_a_list", "not_json", "huge_message", "blocked", "unreachable"],
)
async def test_failures_are_told_apart(
    tmp_path: Path, site: ScriptSite, body: str, kind: str, said: str
) -> None:
    result = await scrape(tmp_path, body, f"{site.url}/blocked/")
    assert (result.error_kind, result.records) == (kind, [])
    assert said in (result.error or "")
    assert len(result.error or "") <= executor.ERROR_TAIL
    assert len(result.stderr_tail) <= executor.STDERR_TAIL


async def test_a_guard_violation_starts_no_child(
    tmp_path: Path, spawned: list[subprocess.Popen[bytes]]
) -> None:
    result = await scrape(tmp_path, "import os\ndef scrape(ctx):\n    return []\n")
    assert result.error_kind == "guard_violation"
    assert "os" in (result.error or "")
    assert result.stderr_tail == ""
    assert spawned == []


def stand_in(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    """Run `code` in place of the script child; `sys.argv[1]` is the result file."""
    monkeypatch.setattr(
        executor, "_command", lambda *a, out, **kw: [sys.executable, "-c", code, str(out)]
    )


ANSWER = (
    "import json, os, sys\n"
    "def answer(records):\n"
    "    with open(sys.argv[1] + '.part', 'w') as f:\n"
    "        json.dump({'records': records, 'error': None}, f)\n"
    "    os.replace(sys.argv[1] + '.part', sys.argv[1])\n"
)


async def test_the_child_sees_no_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secrets = ("DATABASE_URL", "LLM_API_KEYS", "STORAGE_ACCESS_KEY", "MY_PRIVATE_THING")
    for name in secrets:
        monkeypatch.setenv(name, "hunter2")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "browsers"))
    monkeypatch.delenv("LYNX_ENV_FILE", raising=False)
    (tmp_path / ".env").write_text("SDK_USER_AGENT=from-a-dot-env\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    stand_in(
        monkeypatch,
        ANSWER + "from lynxlib.core.config import BaseConfig\n"
        "class S(BaseConfig):\n    my_private_thing: str = ''\n"
        "answer([{'env': dict(os.environ), 'cwd': os.getcwd(), 'loaded': S().my_private_thing}])\n",
    )
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert result.error_kind is None, result.stderr_tail
    ((seen),) = result.records
    env = {k.upper(): v for k, v in seen["env"].items()}
    assert "hunter2" not in env.values()
    assert not set(secrets) & set(env)
    assert env["LYNX_ENV_FILE"] == os.devnull
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(tmp_path / "browsers")
    assert env["SDK_MAX_PAGES"] == str(FAST.sdk_max_pages)
    assert env["SDK_REQUEST_DELAY_S"] == "0.0"
    assert Path(seen["cwd"]) != tmp_path
    assert seen["loaded"] == ""


# A child and a grandchild that both outlive any limit, their ids written to a file.
def hanging(pids: Path, then: str = "time.sleep(600)") -> str:
    return (
        ANSWER + "import subprocess, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
        f"with open({str(pids)!r}, 'w') as f:\n    f.write(f'{{os.getpid()}} {{g.pid}}')\n"
        f"{then}\n"
    )


def read_pids(path: Path) -> list[int]:
    return [int(p) for p in path.read_text().split()]


async def test_a_timeout_kills_grandchildren(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[subprocess.Popen[bytes]]
) -> None:
    pids = tmp_path / "pids"
    stand_in(monkeypatch, hanging(pids))
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"), timeout_s=3)
    assert result.error_kind == "timeout"
    assert "3" in (result.error or "")
    assert wait_gone([*read_pids(pids), spawned[0].pid]) == []


async def test_a_finished_child_leaves_no_process_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    stand_in(monkeypatch, hanging(pids, "answer([{'n': 1}])\nsys.stdin.read()"))
    started = time.monotonic()
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert (result.error_kind, result.records) == (None, [{"n": 1}])
    assert time.monotonic() - started < 30
    assert wait_gone(read_pids(pids)) == []


async def test_cancelling_stops_the_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[subprocess.Popen[bytes]]
) -> None:
    pids = tmp_path / "pids"
    stand_in(monkeypatch, hanging(pids))
    task = asyncio.create_task(run(write_script(tmp_path, "def scrape(ctx):\n    return []\n")))
    async with asyncio.timeout(30):
        while not (pids.exists() and len(pids.read_text().split()) == 2):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert spawned[0].returncode is not None  # reaped before the cancellation went on
    assert wait_gone(read_pids(pids)) == []


async def test_a_real_script_that_hangs_is_stopped(
    tmp_path: Path, spawned: list[subprocess.Popen[bytes]]
) -> None:
    path = write_script(tmp_path, "def scrape(ctx):\n    while True:\n        pass\n")
    result = await run(path, timeout_s=3)
    assert result.error_kind == "timeout"
    assert wait_gone([spawned[0].pid]) == []


async def test_the_result_and_stderr_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(executor, "MAX_RESULT_BYTES", 1000)
    stand_in(
        monkeypatch,
        ANSWER + "sys.stderr.write('a' * 3_000_000 + 'the end')\nsys.stderr.flush()\n"
        "answer([{'t': 'x' * 2000}])\n",
    )
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert result.error_kind == "script_error"
    assert "larger than" in (result.error or "")
    assert result.stderr_tail.endswith("the end")
    assert len(result.stderr_tail) == executor.STDERR_TAIL


@pytest.mark.parametrize(
    "written",
    [None, "not json", json.dumps([1]), json.dumps({"records": [1], "error": None})],
    ids=["nothing", "garbled", "no_keys", "not_records"],
)
async def test_a_child_that_gives_no_valid_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str | None
) -> None:
    code = "import sys\nsys.exit(7)\n"
    if written is not None:
        code = f"import sys\nopen(sys.argv[1], 'w').write({written!r})\nsys.exit(7)\n"
    stand_in(monkeypatch, code)
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert result.error_kind == "script_error"
    assert "no valid output" in (result.error or "")
    # an exit code means something only for a child that left no result
    assert ("exit 7" in (result.error or "")) == (written is None)


def test_headed_mode_uses_a_virtual_screen_only_where_there_is_none() -> None:
    def screen(mode: str, platform: str, env: dict[str, str]) -> list[str]:
        return executor._screen(mode, FAST, platform, env)

    wrapped = screen("headed", "linux", {})
    assert wrapped[:2] == ["xvfb-run", "-a"]
    assert "-screen 0 1280x900x24" in wrapped
    assert screen("headless", "linux", {}) == []
    assert screen("headed", "linux", {"DISPLAY": ":0"}) == []
    assert screen("headed", "linux", {"WAYLAND_DISPLAY": "w"}) == []
    assert screen("headed", "win32", {}) == []


async def test_a_missing_virtual_screen_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(executor, "_screen", lambda *a: ["no-such-xvfb-run"])
    with pytest.raises(ConfigError, match="no-such-xvfb-run"):
        await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"), mode="headed")


async def test_the_record_cap(tmp_path: Path) -> None:
    result = await scrape(tmp_path, "def scrape(ctx):\n    return [{}] * 50_001\n")
    assert (result.error_kind, result.records) == ("script_error", [])
    assert "more than 50000 records" in (result.error or "")


@pytest.mark.parametrize("claimed", ["timeout", "ok", "", 7, ["blocked"]])
async def test_the_child_cannot_name_a_kind_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claimed: object
) -> None:
    error = {"kind": claimed, "message": "m"}
    text = json.dumps({"records": [], "error": error})
    stand_in(monkeypatch, f"import sys\nopen(sys.argv[1], 'w').write({text!r})\n")
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert result.error_kind == "script_error"


async def test_a_child_that_crashes_leaves_no_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    stand_in(monkeypatch, hanging(pids, "os._exit(7)"))
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert "exit 7" in (result.error or "")
    assert wait_gone(read_pids(pids)) == []


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows'")
async def test_taskkill_stops_the_tree_when_there_is_no_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    monkeypatch.setattr(tree, "_new_container", lambda process: None)
    stand_in(monkeypatch, hanging(pids))
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"), timeout_s=3)
    assert result.error_kind == "timeout"
    assert wait_gone(read_pids(pids)) == []


async def test_cancelling_several_scripts_leaves_the_loop_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[subprocess.Popen[bytes]]
) -> None:
    real = tree.ProcessTree.kill

    def slow(self: tree.ProcessTree) -> None:
        time.sleep(1)  # as a busy machine would be
        real(self)

    monkeypatch.setattr(tree.ProcessTree, "kill", slow)
    path = write_script(tmp_path, "def scrape(ctx):\n    return []\n")
    files = [tmp_path / f"pids{n}" for n in range(3)]
    tasks = []
    for pids in files:
        stand_in(monkeypatch, hanging(pids))
        tasks.append(asyncio.create_task(run(path)))
        async with asyncio.timeout(30):
            while not (pids.exists() and len(pids.read_text().split()) == 2):  # noqa: ASYNC110
                await asyncio.sleep(0.05)
    gaps: list[float] = []

    async def tick() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.02)
            gaps.append(time.monotonic() - last)
            last = time.monotonic()

    ticking = asyncio.create_task(tick())
    await asyncio.sleep(0.1)
    for task in tasks:
        task.cancel()
    await asyncio.sleep(0.2)
    for task in tasks:
        task.cancel()  # again, while the first is still being dealt with
    done = await asyncio.gather(*tasks, return_exceptions=True)
    ticking.cancel()
    assert all(isinstance(d, asyncio.CancelledError) for d in done), done
    assert all(c.returncode is not None for c in spawned)  # reaped before it went on
    assert len(gaps) > 20
    assert max(gaps) < 0.5
    assert wait_gone([p for f in files for p in read_pids(f)]) == []


def looping(folder: Path, url: str) -> Path:
    """A script that says it is running, by a request, and never ends."""
    body = "def scrape(ctx):\n    ctx.http.get(ctx.site_url)\n    while True:\n        pass\n"
    return write_script(folder, body)


def wait_for_request(site: ScriptSite, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30
    while "/static/items" not in site.requested:
        assert proc.poll() is None
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_the_child_ends_when_its_stdin_does(tmp_path: Path, site: ScriptSite) -> None:
    url = f"{site.url}/static/items"
    cmd = executor._command(
        looping(tmp_path, url),
        site_url=url,
        allowed_domains=["127.0.0.1"],
        mode="headless",
        settings=FAST,
        out=tmp_path / "out.json",
        proxy="127.0.0.1:9",
    )
    env = executor._child_env(FAST, str(tmp_path))
    site.requested.clear()
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, env=env, cwd=tmp_path, start_new_session=True
    )
    try:
        wait_for_request(site, proc)
        below = list(descendants(proc.pid))  # on Windows the launcher starts the interpreter
        assert proc.stdin
        proc.stdin.close()  # all a parent that was killed leaves behind
        assert wait_gone([proc.pid, *below]) == []
    finally:
        proc.kill()
        proc.wait()


def test_a_killed_parent_takes_the_script_with_it(tmp_path: Path, site: ScriptSite) -> None:
    url = f"{site.url}/static/items"
    site.requested.clear()
    parent = start_parent(looping(tmp_path, url), url)
    try:
        assert parent.stdout
        pid = int(parent.stdout.readline())
        wait_for_request(site, parent)
        below = list(descendants(pid))
        assert below
        os.kill(pid, signal.SIGTERM)  # on Windows, ends it at once
        assert wait_gone(below) == []
    finally:
        parent.kill()
        parent.wait()
        parent.stdout.close()


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
async def test_http_reaches_no_private_address_unasked(
    tmp_path: Path, site: ScriptSite, host: str
) -> None:
    url = f"http://{host}:{site.httpd.server_port}/api/items"
    body = "def scrape(ctx):\n    ctx.http.get(ctx.site_url)\n    return []\n"
    site.requested.clear()
    result = await run_script(
        write_script(tmp_path, body),
        site_url=url,
        allowed_domains=[host],
        mode="headless",
        settings=ScriptSettings(sdk_request_delay_s=0, sdk_retries=0),
        timeout_s=60,
    )
    assert result.error_kind == "unreachable", result
    assert "not public" in (result.error or "")
    assert site.requested == []


async def test_the_parent_refuses_too_many_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in(monkeypatch, ANSWER + "answer([{}] * 50_001)\n")
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert (result.error_kind, result.records) == ("script_error", [])
    assert "more than 50000 records" in (result.error or "")


def test_the_result_cap() -> None:
    assert executor.MAX_RESULT_BYTES == 20_000_000


async def test_old_folders_of_killed_runs_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    old, recent, unrelated = (tmp_path / n for n in ("lynx-exec-old", "lynx-exec-new", "other"))
    for folder in (old, recent, unrelated):
        (folder / "profile").mkdir(parents=True)
    days_ago = time.time() - 2 * 86_400
    for folder in (old, unrelated):
        os.utime(folder, (days_ago, days_ago))
    stand_in(monkeypatch, ANSWER + "answer([])\n")
    result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert result.error_kind is None, result.error
    assert not old.exists()
    assert recent.exists()
    assert unrelated.exists()


async def test_a_running_scripts_folder_stays_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    pids = tmp_path / "pids"
    stand_in(monkeypatch, hanging(pids))
    task = asyncio.create_task(run(write_script(tmp_path, "def scrape(ctx):\n    return []\n")))
    try:
        async with asyncio.timeout(30):
            while not pids.exists():  # noqa: ASYNC110
                await asyncio.sleep(0.05)
        ((folder),) = tmp_path.glob("lynx-exec-*")  # noqa: ASYNC240
        os.utime(folder, (0, 0))  # as if it had run for days
        await asyncio.sleep(0.5)
        assert time.time() - folder.stat().st_mtime < 60
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_a_child_that_lingers_after_answering_is_killed_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[subprocess.Popen[bytes]]
) -> None:
    stand_in(monkeypatch, ANSWER + "import time\nanswer([])\ntime.sleep(600)\n")
    async with asyncio.timeout(30):
        result = await run(write_script(tmp_path, "def scrape(ctx):\n    return []\n"))
    assert result.error_kind is None
    assert spawned[0].returncode is not None


DETAILS = """
def scrape(ctx):
    def fetch(item):
        if item["ref"] == 2:
            raise ValueError("no page")
        return {"text": "read"}

    items = ctx.paginate(lambda n: [{"title": str(n), "ref": n}], max_pages=3)
    return ctx.fetch_details(items, fetch)
"""


async def run_text(source: str, **kwargs: Any) -> ExecResult:
    return await run_source(
        source,
        site_url="http://127.0.0.1/",
        allowed_domains=["127.0.0.1"],
        mode="headless",
        settings=FAST,
        timeout_s=60,
        **kwargs,
    )


async def test_a_source_run_skips_known_items_and_says_what_is_missing() -> None:
    many = [str(n) for n in range(3, 20_000)]  # more than a command line holds
    result = await run_text(HEAD + DETAILS, known=many, known_key="ref")
    assert result.error_kind is None, result.stderr_tail
    assert [r.get("text") for r in result.records] == ["read", None, None]
    assert (result.complete, result.details, result.details_failed) == (False, 2, 1)


async def test_a_caller_may_set_the_result_cap() -> None:
    result = await run_text(HEAD + DETAILS, max_result_bytes=10)
    assert "larger than 10 bytes" in (result.error or "")
