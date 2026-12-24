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
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import lynxlib
from lynxlib.core.errors import ConfigError
from lynxlib.core.log import get_logger
from lynxlib.scripts.child import ERROR_KINDS, ERROR_TAIL, MAX_RECORDS
from lynxlib.scripts.guard import GuardViolation, ensure_safe
from lynxlib.scripts.proxy import Proxy
from lynxlib.scripts.settings import ScriptSettings
from lynxlib.scripts.tree import ProcessTree, in_own_thread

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


@dataclass
class ExecResult:
    records: list[dict[str, Any]]
    error_kind: str | None
    error: str | None
    duration_ms: int
    stderr_tail: str
    complete: bool = True  # False: the script may have left records out
    details: int = 0  # detail fetches tried,
    details_failed: int = 0  # and those that failed, whose items lack their details


def inherited_env() -> dict[str, str]:
    """The allowed part of this process's environment, for a child that reads what sites send."""
    names = _ENV_WINDOWS if sys.platform == "win32" else _ENV_POSIX
    return {
        k: v
        for k, v in os.environ.items()
        if k.upper() in names
        or k == "PLAYWRIGHT_BROWSERS_PATH"
        or (sys.platform != "win32" and k.startswith("LC_"))
    }


def _child_env(settings: ScriptSettings, folder: str) -> dict[str, str]:
    env = inherited_env()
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
    known: Path | None = None,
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
        *([f"--known={known}"] if known else []),
    ]


@dataclass
class _Answer:
    records: list[dict[str, Any]] = field(default_factory=list)
    error_kind: str | None = None
    error: str | None = None
    complete: bool = True
    details: int = 0
    details_failed: int = 0


def _drain(child: subprocess.Popen[bytes], tail: bytearray) -> None:
    assert child.stderr
    with child.stderr as pipe:
        while chunk := os.read(pipe.fileno(), 65536):
            tail += chunk
            del tail[: -STDERR_TAIL * 4]  # enough bytes for that many characters


def _supervise(
    command: Callable[[Path], tuple[list[str], dict[str, str]]],
    limit: float,
    max_bytes: int,
    stop: threading.Event,
    tail: bytearray,
) -> _Answer:
    """One script from its temporary folder to its removal. `command` is what to run there."""
    remove_stale(FOLDER_PREFIX)
    folder = Path(tempfile.mkdtemp(prefix=FOLDER_PREFIX))
    try:
        out = folder / "out.json"
        cmd, env = command(folder)
        timed_out, exit_code = _watch(cmd, env, folder, out, limit, stop, tail)
        if timed_out:
            return _Answer([], "timeout", f"timed out after {limit}s")
        return _result(out, exit_code, max_bytes)
    finally:
        remove_folder(folder)


def remove_stale(prefix: str) -> None:
    """The folders of runs whose parent was killed: nothing else is left to remove them."""
    for folder in Path(tempfile.gettempdir()).glob(f"{prefix}*"):
        with contextlib.suppress(OSError):
            if time.time() - folder.stat().st_mtime > STALE_S:
                shutil.rmtree(folder)


def remove_folder(folder: Path) -> None:
    """Windows lets go of a killed process's files a moment after it dies."""
    for _ in range(50):
        try:
            shutil.rmtree(folder)
        except OSError:
            time.sleep(0.1)
        else:
            return
    log.warning("executor.folder", "Could not remove a temporary folder", folder=str(folder))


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
    timed out, and the exit code if the child had already ended."""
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
        exit_code = child.poll()
    finally:
        tree.kill()
        child.stdin.close()
        reader.join(2)  # a process that escaped the tree may still hold the pipe
    return timed_out, exit_code


def _result(out: Path, exit_code: int | None, max_bytes: int) -> _Answer:
    """What the child left."""
    try:
        if out.stat().st_size > max_bytes:
            return _Answer([], "script_error", f"result larger than {max_bytes} bytes")
        data = json.loads(out.read_text(encoding="utf-8"))
        records, error = data["records"], data["error"]
        if error:
            kind = error["kind"] if error["kind"] in ERROR_KINDS else "script_error"
            return _Answer([], kind, str(error["message"])[:ERROR_TAIL])
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise TypeError("records is not a list of dicts")
        if len(records) > MAX_RECORDS:
            error = f"scrape() returned more than {MAX_RECORDS} records"
            return _Answer([], "script_error", error)
        return _Answer(
            records,
            complete=bool(data.get("complete", True)),
            details=int(data.get("details", 0)),
            details_failed=int(data.get("details_failed", 0)),
        )
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        left = "" if out.exists() else f" (exit {exit_code})"
        return _Answer([], "script_error", f"no valid output from script process{left}")


async def run_script(
    script: Path,
    *,
    site_url: str,
    allowed_domains: list[str],
    mode: str,
    settings: ScriptSettings,
    timeout_s: float | None = None,
    known: Collection[str] = (),
    known_key: str = "id",
    max_result_bytes: int | None = None,
) -> ExecResult:
    """Run `scrape(ctx)` of `script` in a child process. Cancelling kills it first.

    A script's failure is in the result's `error_kind`; only a server unfit to run it raises.
    `known` holds the `known_key`s of the items whose details are stored already:
    `ctx.fetch_details` leaves them as they are. A larger result than `max_result_bytes`
    (`MAX_RESULT_BYTES` when left out) is refused.
    """
    source = await asyncio.to_thread(script.read_text, encoding="utf-8")
    path = await asyncio.to_thread(script.resolve)
    return await _run(
        source,
        path,
        site_url=site_url,
        allowed_domains=allowed_domains,
        mode=mode,
        settings=settings,
        timeout_s=timeout_s,
        known=known,
        known_key=known_key,
        max_result_bytes=max_result_bytes,
    )


async def run_source(
    source: str,
    *,
    site_url: str,
    allowed_domains: list[str],
    mode: str,
    settings: ScriptSettings,
    timeout_s: float | None = None,
    known: Collection[str] = (),
    known_key: str = "id",
    max_result_bytes: int | None = None,
) -> ExecResult:
    """`run_script` for a script that is not in a file."""
    return await _run(
        source,
        None,
        site_url=site_url,
        allowed_domains=allowed_domains,
        mode=mode,
        settings=settings,
        timeout_s=timeout_s,
        known=known,
        known_key=known_key,
        max_result_bytes=max_result_bytes,
    )


async def _run(
    source: str,
    script: Path | None,
    *,
    site_url: str,
    allowed_domains: list[str],
    mode: str,
    settings: ScriptSettings,
    timeout_s: float | None,
    known: Collection[str],
    known_key: str,
    max_result_bytes: int | None,
) -> ExecResult:
    started = time.monotonic()
    tail = bytearray()
    name = str(script or site_url)

    def done(answer: _Answer) -> ExecResult:
        ms = int((time.monotonic() - started) * 1000)
        stderr = tail.decode(errors="replace")[-STDERR_TAIL:]
        if answer.error_kind:
            log.info("executor.error", "Script failed", script=name, kind=answer.error_kind)
        else:
            log.info("executor.ok", "Script finished", script=name, records=len(answer.records))
        return ExecResult(
            answer.records,
            answer.error_kind,
            answer.error,
            ms,
            stderr,
            answer.complete,
            answer.details,
            answer.details_failed,
        )

    try:
        ensure_safe(source)
    except GuardViolation as e:
        return done(_Answer([], "guard_violation", e.message[:ERROR_TAIL]))
    limit = settings.scrape_timeout_s if timeout_s is None else timeout_s
    max_bytes = MAX_RESULT_BYTES if max_result_bytes is None else max_result_bytes

    # All the browser fetches goes through this; it stays up until the script's processes
    # are gone.
    async with Proxy(allowed_domains, settings.sdk_private_hosts) as proxy:

        def command(folder: Path) -> tuple[list[str], dict[str, str]]:
            path = script
            if path is None:
                path = folder / "script.py"
                path.write_text(source, encoding="utf-8", newline="\n")
            ids = None
            if known:  # in a file: a command line would not hold thousands
                ids = folder / "known.json"
                text = json.dumps({"known": list(known), "known_key": known_key})
                ids.write_text(text, encoding="utf-8")
            cmd = _command(
                path,
                site_url=site_url,
                allowed_domains=allowed_domains,
                mode=mode,
                settings=settings,
                out=folder / "out.json",
                proxy=f"127.0.0.1:{proxy.port}",
                known=ids,
            )
            return cmd, _child_env(settings, str(folder))

        def supervise(stop: threading.Event) -> _Answer:
            return _supervise(command, limit, max_bytes, stop, tail)

        # Killed, reaped and cleared away before a cancellation goes on.
        return done(await in_own_thread(supervise, "lynx-script"))
