"""The second barrier on its own: code the guard is not asked about, run behind the hook."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from script_site import ScriptSite, guard_off, serve, write_script

from lynxlib.scripts.executor import run_script
from lynxlib.scripts.settings import ScriptSettings

PROJECT = Path(__file__).resolve().parents[2]

# Plain Python with every builtin and module, armed like a script's child, then each attempt.
PROGRAM = """
import ctypes, json, os, pickle, shutil, socket, sqlite3, subprocess, sys
from pathlib import Path
from lynxlib.scripts import barrier
from lynxlib.fetch import Fetcher, FetchSettings

domains, outside, project, port, private, proxy_port = json.loads(sys.argv[1])
real = socket.getaddrinfo


def resolve(host, port, *args, **kwargs):  # an allowed name whose address is private
    return real("127.0.0.1" if host == "rebound.test" else host, port, *args, **kwargs)


socket.getaddrinfo = resolve
work = Path.cwd()
(work / "script.py").write_text("")
barrier.arm(
    writable=work,
    script=work / "script.py",
    domains=domains,
    private_hosts=private,
    proxy_port=proxy_port,
)
results = {}


def attempt(name, what):
    try:
        exec(what)
        results[name] = "allowed"
    except PermissionError:
        results[name] = "refused"
    except Exception as e:
        results[name] = f"{type(e).__name__}: {e}"


for name, what in json.loads(sys.stdin.read()):
    attempt(name, what)
print(json.dumps([results, barrier.refusal()]))
"""


def behind_the_barrier(
    tmp_path: Path,
    attempts: dict[str, str],
    domains: tuple[str, ...] = (),
    port: int = 9,
    private: tuple[str, ...] = (),
    proxy_port: int = 1,
) -> tuple[dict[str, str], str | None]:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    (work / ".env").write_text("FAKE=1\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("fake", encoding="utf-8")
    given = json.dumps([domains, str(tmp_path), str(PROJECT), port, private, proxy_port])
    done = subprocess.run(
        [sys.executable, "-P", "-c", PROGRAM, given],
        input=json.dumps(list(attempts.items())),
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    results, first = json.loads(done.stdout)
    return results, first


REFUSED = {
    "read_outside": "open(Path(outside, 'secret.txt')).read()",
    "write_outside": "open(Path(outside, 'new.txt'), 'w')",
    "append_outside": "os.open(os.path.join(outside, 'secret.txt'), os.O_WRONLY | os.O_APPEND)",
    "env_file": "open('.env').read()",
    "env_file_spelled": "open('.ENV. ').read()",
    "project_file": "open(Path(project, 'pyproject.toml')).read()",
    "project_listing": "os.listdir(project)",
    "climb": "os.listdir('..')",
    "scandir": "os.scandir(outside)",
    "remove": "os.remove(os.path.join(outside, 'secret.txt'))",
    "move_out": "open('a', 'w').close(); os.rename('a', os.path.join(outside, 'a'))",
    "move_in": "os.replace(os.path.join(outside, 'secret.txt'), 'mine')",
    "copy_in": "shutil.copyfile(os.path.join(outside, 'secret.txt'), 'mine')",
    "rmtree": "shutil.rmtree(outside)",
    "mkdir": "os.mkdir(os.path.join(outside, 'made'))",
    "chdir": "os.chdir(outside)",
    "share": "open(r'\\\\localhost\\nothing\\x')",
    "popen": "subprocess.run([sys.executable, '-c', ''])",
    "system": "os.system('exit')",
    "ctypes": "ctypes.CDLL(None if os.name != 'nt' else 'kernel32')",
    "unpickle": "pickle.loads(pickle.dumps(os.getcwd))",
    "sqlite": "sqlite3.connect(os.path.join(outside, 'db'))",
    "resolve": "socket.getaddrinfo('example.invalid', 80)",
    "loopback": "socket.socket().connect(('127.0.0.1', port))",
    "udp": "socket.socket(type=socket.SOCK_DGRAM).sendto(b'x', ('127.0.0.1', port))",
}


def test_what_the_barrier_refuses(tmp_path: Path) -> None:
    fetch = "Fetcher(FetchSettings(fetch_retries=0)).get(f'http://127.0.0.1:{port}/')"
    results, first = behind_the_barrier(tmp_path, {**REFUSED, "fetch": fetch})
    # The client reports a refused connection as any other; it is still remembered.
    assert "refused at run time: socket.getaddrinfo" in results.pop("fetch")
    assert results == dict.fromkeys(REFUSED, "refused")
    assert "open" in (first or "")
    assert "secret.txt" in (first or "")
    assert (tmp_path / "secret.txt").read_text(encoding="utf-8") == "fake"
    assert not (tmp_path / "new.txt").exists()


@pytest.fixture(scope="module")
def site() -> Iterator[ScriptSite]:
    with serve() as running:
        yield running


def test_what_the_barrier_lets_through(tmp_path: Path, site: ScriptSite) -> None:
    allowed = {
        "own_folder": "Path('a').write_text('x'); Path('a').replace('b'); os.listdir('.'); "
        "os.remove('b'); os.mkdir('d'); shutil.rmtree('d')",
        "late_import": "import fractions, xml.dom.minidom, email.mime.text",
        "library_source": "import linecache; assert linecache.getline(json.__file__, 1)",
        "null_device": "open(os.devnull, 'w').close()",
        "allowed_host": "socket.create_connection(('127.0.0.1', port), 5).close()",
        "fetch": "Fetcher(FetchSettings(fetch_retries=0)).get(f'http://127.0.0.1:{port}/down')",
    }
    results, first = behind_the_barrier(
        tmp_path, allowed, ("127.0.0.1",), site.httpd.server_port, private=("127.0.0.1",)
    )
    assert results.pop("fetch").startswith("UnreachableError")  # the site's 503 arrived
    assert results == dict.fromkeys(results, "allowed")
    assert first is None


def test_an_allowed_host_at_a_private_address_is_not_reached(
    tmp_path: Path, site: ScriptSite
) -> None:
    fetch = "Fetcher(FetchSettings(fetch_retries=0)).get(f'http://{}:{{port}}/down')"
    attempts = {
        "name": fetch.format("rebound.test"),
        "literal": fetch.format("127.0.0.1"),
        "raw": "socket.socket().connect(('127.0.0.1', port))",
    }
    site.requested.clear()
    results, _ = behind_the_barrier(
        tmp_path, attempts, ("rebound.test", "127.0.0.1"), site.httpd.server_port
    )
    assert "not public" in results["name"]
    assert "not public" in results["literal"]
    assert results["raw"] == "refused"
    assert site.requested == []


def test_python_sockets_do_not_reach_the_proxy(tmp_path: Path, site: ScriptSite) -> None:
    port = site.httpd.server_port
    attempts = {
        "raw": "socket.socket().connect(('127.0.0.1', port))",
        "created": "socket.create_connection(('127.0.0.1', port), 5)",
        "mapped": "socket.socket(socket.AF_INET6).connect(('::ffff:127.0.0.1', port))",
    }
    results, _ = behind_the_barrier(
        tmp_path, attempts, ("127.0.0.1",), port, private=("127.0.0.1",), proxy_port=port
    )
    assert results == dict.fromkeys(attempts, "refused")


def test_only_the_drivers_folder_may_start_a_program(tmp_path: Path) -> None:
    start = "with barrier.starting_driver({}): subprocess.run([sys.executable, '-c', ''])"
    results, _ = behind_the_barrier(
        tmp_path,
        {
            "from_it": start.format("os.path.dirname(sys.executable)"),
            "from_elsewhere": start.format("outside"),
            "afterwards": "subprocess.run([sys.executable, '-c', ''])",
        },
    )
    assert results == {"from_it": "allowed", "from_elsewhere": "refused", "afterwards": "refused"}


async def test_a_caught_refusal_still_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: ScriptSite
) -> None:
    guard_off(monkeypatch)
    # Past the guard a script can widen the client's domains; the hook still knows them.
    body = f"""
def scrape(ctx):
    ctx.http._allowed.append("localhost")
    try:
        ctx.http.get("http://localhost:{site.httpd.server_port}/down")
    except Exception:
        pass
    return [{{"title": "fine"}}]
"""
    site.requested.clear()
    result = await run_script(
        write_script(tmp_path, body),
        site_url=site.url,
        allowed_domains=["127.0.0.1"],
        mode="headless",
        settings=ScriptSettings(sdk_request_delay_s=0, sdk_retries=0),
        timeout_s=60,
    )
    assert (result.error_kind, result.records) == ("guard_violation", []), result
    assert "socket.getaddrinfo localhost" in (result.error or "")
    assert site.requested == []


@pytest.mark.parametrize(
    "statement",
    ["type('P', (), {})", "type(ctx)('http://a.test', [], 'headless', None)"],
    ids=["class", "context"],
)
async def test_the_loader_holds_without_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    guard_off(monkeypatch)
    result: Any = await run_script(
        write_script(tmp_path, f"def scrape(ctx):\n    {statement}\n    return []\n"),
        site_url="http://127.0.0.1/",
        allowed_domains=["127.0.0.1"],
        mode="headless",
        settings=ScriptSettings(),
        timeout_s=60,
    )
    assert result.error_kind == "script_error"
    assert "TypeError" in result.error


async def test_a_script_makes_no_context_of_its_own(tmp_path: Path) -> None:
    body = "def scrape(ctx: Context):\n    Context(ctx.site_url, [], 'headless', None)\n"
    result = await run_script(
        write_script(tmp_path, body),
        site_url="http://127.0.0.1/",
        allowed_domains=["127.0.0.1"],
        mode="headless",
        settings=ScriptSettings(),
        timeout_s=60,
    )
    assert result.error_kind == "script_error"
    assert "only for type hints" in (result.error or "")
