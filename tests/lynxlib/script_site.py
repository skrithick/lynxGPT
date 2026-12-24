"""A loopback site for the scraper script tests, and what they share to watch processes."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from lynxlib.scripts import executor

PER_PAGE = 10

HEAD = (
    "from lynxlib.scripts import Context\n"
    'META = {"slug": "t", "version": 1, "sdk": 1, "strategy": "api", '
    '"allowed_domains": ["127.0.0.1"]}\n\n'
)


def write_script(folder: Path, body: str) -> Path:
    path = folder / "script.py"
    path.write_text(HEAD + body, encoding="utf-8")
    return path


_UNGUARDED = (
    "from lynxlib.scripts import child; child.ensure_safe = lambda source: None; child.main()"
)


def guard_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run scripts as if the static guard had let them through: the real child, unchecked."""
    real = executor._command

    def command(*args: Any, **kwargs: Any) -> list[str]:
        cmd = real(*args, **kwargs)
        at = cmd.index("-m")
        return [*cmd[:at], "-c", _UNGUARDED, *cmd[at + 2 :]]

    monkeypatch.setattr(executor, "_command", command)
    monkeypatch.setattr(executor, "ensure_safe", lambda source: None)


# A process that runs a script, to be killed; it first says which interpreter it is (on Windows
# the venv's `python` is a launcher of another one).
_PARENT = """
import asyncio, os, sys
from pathlib import Path
from lynxlib.scripts.executor import run_script
from lynxlib.scripts.settings import ScriptSettings

print(os.getpid(), flush=True)
asyncio.run(
    run_script(
        Path(sys.argv[1]),
        site_url=sys.argv[2],
        allowed_domains=["127.0.0.1"],
        mode="headless",
        settings=ScriptSettings(sdk_request_delay_s=0, sdk_private_hosts=["127.0.0.1"]),
        timeout_s=300,
    )
)
"""


def start_parent(script: Path, url: str) -> subprocess.Popen[bytes]:
    # A killed parent cannot clear its script's folder away, so that goes beside the script.
    temp = dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(script.parent))
    return subprocess.Popen(
        [sys.executable, "-c", _PARENT, str(script), url],
        stdout=subprocess.PIPE,
        env={**os.environ, **temp},
    )


def cards(start: int, end: int) -> str:
    return "".join(
        f'<li class="card"><a class="link" href="items/{i}">Item {i}</a></li>'
        for i in range(start, end + 1)
    )


def listing(total: int, script: str) -> str:
    return (
        f'<html><body><ul id="list">{cards(1, PER_PAGE)}</ul>'
        f'<button id="more">Load more</button><div style="height:1200px"></div>'
        f"<script>const total={total};let next={PER_PAGE + 1},busy=false;"
        "async function more(){if(busy||next>total)return;busy=true;"
        "const r=await fetch('/fragment?start='+next+'&total='+total);"
        "document.getElementById('list').insertAdjacentHTML('beforeend',await r.text());"
        "next+=10;busy=false;if(next>total)document.getElementById('more').remove();}"
        f"{script}</script></body></html>"
    )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def send(self, body: str, status: int = 200, kind: str = "text/html") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path
        self.server.requested.append(path)  # type: ignore[attr-defined]
        base = f"http://127.0.0.1:{self.server.server_port}"  # type: ignore[attr-defined]
        start = (int(query.get("page", "1")) - 1) * PER_PAGE + 1
        end = min(start + PER_PAGE - 1, 25)
        if path == "/static/items":
            self.send(f"<ul>{cards(start, end).replace('items/', '/static/items/')}</ul>")
        elif path.startswith("/static/items/"):
            self.send('<p class="maker">Static Co</p>')
        elif path == "/api/items":
            rows = [
                {"id": i, "name": f"Item {i}", "link": f"{base}/api/items/{i}"}
                for i in range(start, end + 1)
            ]
            self.send(json.dumps({"results": rows}), kind="application/json")
        elif path == "/fragment":
            first = int(query["start"])
            self.send(cards(first, min(first + PER_PAGE - 1, int(query["total"]))))
        elif path == "/loadmore/":
            self.send(listing(23, "document.getElementById('more').onclick=more;"))
        elif path == "/lastpage/":
            self.send(
                '<button id=next onclick="this.dataset.n=1+ +(this.dataset.n||0);'
                "this.disabled=this.dataset.n=='2'\">Next</button>"
            )
        elif path == "/down/":
            self.send("<p>back soon</p>", 503)
        elif path == "/scroll/":
            self.send(
                listing(
                    24,
                    "addEventListener('scroll',()=>{if(innerHeight+scrollY>="
                    "document.body.scrollHeight-50)more();});",
                )
            )
        elif path == "/frames/":
            self.send('<h1>Host</h1><iframe src="/frames/board"></iframe>')
        elif path == "/frames/board":
            self.send("".join(f'<p class="opening">{i}</p>' for i in range(8)))
        elif path == "/blocked/":
            agent = self.headers.get("User-Agent", "")
            if "Chrome" in agent and "Headless" not in agent and "Mozilla" in agent:
                self.send(f"<ul>{cards(1, 6)}</ul>")
            else:
                self.send("checking your browser", 403)
        elif path == "/redir":
            self.send_response(302)
            port = self.server.server_port  # type: ignore[attr-defined]
            self.send_header("Location", f"http://localhost:{port}/internal")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/internal":
            self.send("<p>INTERNAL</p>")
        elif path == "/down":
            self.send("down", 503)
        else:
            self.send("no", 404)


class ScriptSite:
    def __init__(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.requested = self.requested = []  # type: ignore[attr-defined]
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"


@contextmanager
def serve() -> Iterator[ScriptSite]:
    site = ScriptSite()
    thread = threading.Thread(target=site.httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield site
    finally:
        site.httpd.shutdown()
        site.httpd.server_close()


def alive(pid: int) -> bool:
    if sys.platform == "win32":  # `os.kill(pid, 0)` would send Ctrl+C
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except OSError:
        return False
    return state != "Z"


def wait_gone(pids: list[int], timeout_s: float = 10) -> list[int]:
    """The ids still running after the wait: none when all went."""
    deadline = time.monotonic() + timeout_s
    while (left := [p for p in pids if alive(p)]) and time.monotonic() < deadline:
        time.sleep(0.1)
    return left


def descendants(pid: int) -> dict[int, str]:
    """The processes below `pid`, with their names."""
    if sys.platform == "win32":
        shell = os.path.join(
            os.environ["SYSTEMROOT"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
        )
        query = (
            "Get-CimInstance Win32_Process | ForEach-Object "
            "{ '{0} {1} {2}' -f $_.ProcessId, $_.ParentProcessId, $_.Name }"
        )
        out = subprocess.run(
            [shell, "-NoProfile", "-Command", query], capture_output=True, text=True, check=True
        ).stdout
        rows = [line.split(" ", 2) for line in out.splitlines() if line.strip()]
        table = [(int(p), int(parent), name) for p, parent, name in rows]
    else:
        table = []
        for stat in Path("/proc").glob("[0-9]*/stat"):
            try:
                text = stat.read_text()
            except OSError:
                continue
            name = text[text.index("(") + 1 : text.rindex(")")]
            table.append((int(stat.parent.name), int(text.rpartition(")")[2].split()[1]), name))
    found: dict[int, str] = {}
    parents = {pid}
    while parents:
        step = {p: name for p, parent, name in table if parent in parents and p not in found}
        found.update(step)
        parents = set(step)
    return found
