"""Run a scraper script in a child process (`child`) and supervise it.

The child gets an environment built from a short allowlist and a temporary working folder, so
its environment holds no secret of the parent's. Files on disk are another matter: the static
`guard` and the run-time `barrier` keep a script from them, and only running scripts as a
separate operating-system user would protect them fully.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import lynxlib
from lynxlib.core.errors import ConfigError
from lynxlib.core.log import get_logger
from lynxlib.scripts.child import ERROR_KINDS, ERROR_TAIL, MAX_RECORDS
from lynxlib.scripts.guard import GuardViolation, ensure_safe
from lynxlib.scripts.proxy import Proxy
from lynxlib.scripts.settings import ScriptSettings
from lynxlib.scripts.tree import ProcessTree

log = get_logger("executor")

# The parent's variables a child may see: what Python and Chromium need, and nothing else.
_ENV_WINDOWS = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "USERPROFILE",
    "LOCALAPPDATA",
)
_ENV_POSIX = (
    "PATH",
    "HOME",
    "LANG",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
)
STDERR_TAIL = 4000
MAX_RESULT_BYTES = 20_000_000  # parsing costs the parent many times its size
FOLDER_PREFIX = "lynx-exec-"
STALE_S = 86_400  # a run keeps its folder's time fresh, so an older one was left behind
_POLL_S = 0.05
EXIT_S = 1.0  # for a child that has left its result to end by itself


@dataclass
class ExecResult:
    records: list[dict[str, Any]]
    error_kind: str | None
    error: str | None
    duration_ms: int
    stderr_tail: str


def _child_env(settings: ScriptSettings, folder: str) -> dict[str, str]:
    names = _ENV_WINDOWS if sys.platform == "win32" else _ENV_POSIX
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in names
        or k == "PLAYWRIGHT_BROWSERS_PATH"
        or (sys.platform != "win32" and k.startswith("LC_"))
    }
    for name in ScriptSettings.model_fields:
        value = getattr(settings, name)
        env[name.upper()] = ",".join(value) if isinstance(value, list) else str(value)
    env["PYTHONPATH"] = str(Path(lynxlib.__file__).resolve().parent.parent)
    env["PYTHONUTF8"] = "1"
    # Its own temporary folder is all it may write to; a browser's profile goes with it.
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = folder
    env["LYNX_ENV_FILE"] = os.devnull
    return env


def _screen(
    mode: str, settings: ScriptSettings, platform: str, env: Mapping[str, str]
) -> list[str]:
    """What goes before the command so that a headed browser has somewhere to draw."""
    if mode != "headed" or platform != "linux" or env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return []
    size = f"{settings.crawl_viewport_width}x{settings.crawl_viewport_height}x24"
    return ["xvfb-run", "-a", "-s", f"-screen 0 {size}"]


def _command(
    script: Path,
    *,
    site_url: str,
    allowed_domains: list[str],
    mode: str,
    settings: ScriptSettings,
    out: Path,
    proxy: str,
) -> list[str]:
    return [
        *_screen(mode, settings, sys.platform, os.environ),
        sys.executable,
        "-P",  # nothing is imported from the working folder
        "-m",
        "lynxlib.scripts.child",
        f"--script={script}",
        f"--site-url={site_url}",
        f"--allowed={','.join(allowed_domains)}",
        f"--mode={mode}",
        f"--out={out}",
        f"--proxy={proxy}",
    ]


_Answer = tuple[list[dict[str, Any]], str | None, str | None]  # records, error kind, error


def _drain(child: subprocess.Popen[bytes], tail: bytearray) -> None:
    assert child.stderr
    with child.stderr as pipe:
        while chunk := os.read(pipe.fileno(), 65536):
            tail += chunk
            del tail[: -STDERR_TAIL * 4]  # enough bytes for that many characters


def _supervise(
    command: Callable[[Path], tuple[list[str], dict[str, str]]],
    limit: float,
    stop: threading.Event,
    tail: bytearray,
) -> _Answer:
    """One script from its temporary folder to its removal. `command` is what to run there."""
    _remove_stale()
    folder = Path(tempfile.mkdtemp(prefix=FOLDER_PREFIX))
    try:
        out = folder / "out.json"
        cmd, env = command(folder)
        timed_out, exit_code = _watch(cmd, env, folder, out, limit, stop, tail)
        if timed_out:
            return [], "timeout", f"timed out after {limit}s"
        return _result(out, exit_code)
    finally:
        _remove(folder)


def _remove_stale() -> None:
    """The folders of runs whose parent was killed: nothing else is left to remove them."""
    for folder in Path(tempfile.gettempdir()).glob(f"{FOLDER_PREFIX}*"):
        with contextlib.suppress(OSError):
            if time.time() - folder.stat().st_mtime > STALE_S:
                shutil.rmtree(folder)


def _remove(folder: Path) -> None:
    """Windows lets go of a killed process's files a moment after it dies."""
    for _ in range(50):
        try:
            shutil.rmtree(folder)
        except OSError:
            time.sleep(0.1)
        else:
            return
    log.warning("executor.folder", "Could not remove a script's folder", folder=str(folder))


def _watch(
    cmd: list[str],
    env: dict[str, str],
    folder: Path,
    out: Path,
    limit: float,
    stop: threading.Event,
    tail: bytearray,
) -> tuple[bool, int | None]:
    """Start the child and wait for a result, the limit or `stop`, then clear up: whether it
    timed out, and the exit code of a child that ended by itself."""
    try:
        tree = ProcessTree(cmd, env=env, cwd=str(folder))
    except FileNotFoundError as e:
        raise ConfigError(f"cannot run {cmd[0]!r}: is it installed?") from e
    child = tree.child
    assert child.stdin
    reader = threading.Thread(target=_drain, args=(child, tail), daemon=True)
    timed_out = False
    exit_code = None
    try:
        reader.start()
        deadline = time.monotonic() + limit
        while not out.exists() and child.poll() is None and not stop.is_set():
            if time.monotonic() >= deadline:
                timed_out = True
                break
            with contextlib.suppress(OSError):
                os.utime(folder)  # in use
            stop.wait(_POLL_S)
        # A child on its way out is not cut off, so its own exit code is seen. The real one
        # waits to be killed, and is after this moment; `stop` ends it at once.
        leave_by = time.monotonic() + EXIT_S
        while out.exists() and child.poll() is None and not stop.is_set():
            if time.monotonic() >= leave_by:
                break
            stop.wait(_POLL_S)
        exit_code = child.poll()
    finally:
        tree.kill()
        child.stdin.close()
        reader.join(2)  # a process that escaped the tree may still hold the pipe
    return timed_out, exit_code


def _result(out: Path, exit_code: int | None) -> _Answer:
    """What the child left."""
    try:
        if out.stat().st_size > MAX_RESULT_BYTES:
            return [], "script_error", f"result larger than {MAX_RESULT_BYTES} bytes"
        data = json.loads(out.read_text(encoding="utf-8"))
        records, error = data["records"], data["error"]
        if error:
            kind = error["kind"] if error["kind"] in ERROR_KINDS else "script_error"
            return [], kind, str(error["message"])[:ERROR_TAIL]
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise TypeError("records is not a list of dicts")
        if len(records) > MAX_RECORDS:
            return [], "script_error", f"scrape() returned more than {MAX_RECORDS} records"
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return [], "script_error", f"no valid output from script process (exit {exit_code})"
    return records, None, None


async def run_script(
    script: Path,
    *,
    site_url: str,
    allowed_domains: list[str],
    mode: str,
    settings: ScriptSettings,
    timeout_s: float | None = None,
) -> ExecResult:
    """Run `scrape(ctx)` of `script` in a child process. Cancelling kills it first.

    A script's failure is in the result's `error_kind`; only a server unfit to run it raises.
    """
    started = time.monotonic()
    tail = bytearray()

    def done(
        records: list[dict[str, Any]], kind: str | None = None, error: str | None = None
    ) -> ExecResult:
        ms = int((time.monotonic() - started) * 1000)
        stderr = tail.decode(errors="replace")[-STDERR_TAIL:]
        if kind:
            log.info("executor.error", "Script failed", script=str(script), kind=kind)
        else:
            log.info("executor.ok", "Script finished", script=str(script), records=len(records))
        return ExecResult(records, kind, error, ms, stderr)

    try:
        ensure_safe(await asyncio.to_thread(script.read_text, encoding="utf-8"))
    except GuardViolation as e:
        return done([], "guard_violation", e.message[:ERROR_TAIL])
    path = await asyncio.to_thread(script.resolve)
    limit = settings.scrape_timeout_s if timeout_s is None else timeout_s

    # All the browser fetches goes through this; it stays up until the script's processes
    # are gone.
    async with Proxy(allowed_domains, settings.sdk_private_hosts) as proxy:

        def command(folder: Path) -> tuple[list[str], dict[str, str]]:
            cmd = _command(
                path,
                site_url=site_url,
                allowed_domains=allowed_domains,
                mode=mode,
                settings=settings,
                out=folder / "out.json",
                proxy=f"127.0.0.1:{proxy.port}",
            )
            return cmd, _child_env(settings, str(folder))

        stop = threading.Event()
        # A thread of this script's own: scripts are long, and the default executor's are
        # shared.
        thread = ThreadPoolExecutor(1, thread_name_prefix="lynx-script")
        waiting = asyncio.get_running_loop().run_in_executor(
            thread, _supervise, command, limit, stop, tail
        )
        thread.shutdown(wait=False)
        try:
            return done(*await asyncio.shield(waiting))
        except asyncio.CancelledError:
            stop.set()
            # Killed, reaped and cleared away before the cancellation goes on, also if
            # cancelled again, and without holding up the event loop.
            while not waiting.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait([waiting])
            waiting.exception()  # seen, if it failed
            raise
