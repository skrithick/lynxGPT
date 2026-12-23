"""Run a scraper script in a child process (`python -m`) and supervise it.

The child gets an environment built from a short allowlist and a temporary working folder, so
no secret of the parent's reaches it. It writes its result to a file there, then waits to be
killed: while it lives, everything it started is still below it and goes with it.
"""

from __future__ import annotations

import argparse
import asyncio
import builtins
import contextlib
import importlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, cast

import lynxlib
from lynxlib.core.errors import ConfigError
from lynxlib.core.log import configure_logging, get_logger
from lynxlib.fetch import BlockedError, UnreachableError, is_allowed_host
from lynxlib.scripts.context import Context
from lynxlib.scripts.guard import ALLOWED_IMPORTS, FORBIDDEN_NAMES, GuardViolation, ensure_safe
from lynxlib.scripts.settings import ScriptSettings

log = get_logger("executor")

# The parent's variables a child may see: what Python and Chromium need, and nothing else.
_ENV_WINDOWS = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "TEMP",
    "TMP",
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
    "TMPDIR",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
)
STDERR_TAIL = 4000
ERROR_TAIL = 2000
MAX_RESULT_BYTES = 50_000_000
STRAY_RATIO = 0.1  # off-host records dropped silently up to this share
_POLL_S = 0.05
_EXIT_S = 5  # for a child that has answered to leave by itself
# Names that lead out of an allowed module, or run text as code.
_WITHHELD = frozenset({"ForwardRef", "evaluate_forward_ref", "get_type_hints"})


@dataclass
class ExecResult:
    records: list[dict[str, Any]]
    error_kind: str | None
    error: str | None
    duration_ms: int
    stderr_tail: str


# --- child ---------------------------------------------------------------------------


def _facades() -> dict[str, ModuleType]:
    """Stand-ins for the allowed modules holding their public names, never another module.

    So `typing.sys` and `lynxlib.scripts.executor` do not exist for a script.
    """
    found: dict[str, ModuleType] = {}
    for name in sorted(ALLOWED_IMPORTS):
        real = importlib.import_module(name)
        # A name of its own: `from x import y` falls back to `sys.modules[x.__name__ + ".y"]`.
        facade = found[name] = ModuleType(f"script:{name}")
        for attr in getattr(real, "__all__", None) or [a for a in dir(real) if a[0] != "_"]:
            value = getattr(real, attr)
            if attr not in _WITHHELD and not isinstance(value, ModuleType):
                setattr(facade, attr, value)
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(found.setdefault(parent, ModuleType(f"script:{parent}")), child, facade)
    return found


def load_script(source: str, filename: str) -> dict[str, Any]:
    """Execute a script that passed the guard, with cut-down builtins and imports."""
    facades = _facades()

    def import_(
        name: str,
        globals: object = None,
        locals: object = None,
        fromlist: Sequence[str] | None = (),
        level: int = 0,
    ) -> ModuleType:
        if level or name not in facades:
            raise ImportError(f"import not allowed: {name}")
        return facades[name if fromlist else name.partition(".")[0]]

    safe = {k: v for k, v in vars(builtins).items() if k not in FORBIDDEN_NAMES}
    safe["__import__"] = import_
    namespace: dict[str, Any] = {"__name__": "lynx_scraper", "__builtins__": safe}
    exec(compile(source, filename, "exec"), namespace)  # noqa: S102
    return namespace


def drop_stray_links(records: list[dict[str, Any]], allowed: list[str]) -> list[dict[str, Any]]:
    """Drop the few records linking off the allowed hosts (menu links caught by a card selector).

    When many do, keep them all so that validation reports the script as wrong instead.
    """
    kept = [
        r
        for r in records
        if not (
            isinstance(u := r.get("url"), str)
            and u.startswith(("http://", "https://"))
            and not is_allowed_host(u, allowed)
        )
    ]
    return kept if len(records) - len(kept) <= len(records) * STRAY_RATIO else records


def _scrape(args: argparse.Namespace) -> list[dict[str, Any]]:
    source = Path(args.script).read_text(encoding="utf-8")
    ensure_safe(source)
    namespace = load_script(source, args.script)
    allowed = [d for d in args.allowed.split(",") if d]
    mode = cast("Literal['headless', 'headed']", args.mode)
    with Context(args.site_url, allowed, mode, ScriptSettings()) as ctx:
        result = namespace["scrape"](ctx)
    if not isinstance(result, list) or not all(isinstance(r, dict) for r in result):
        raise TypeError(f"scrape() must return list[dict], got {type(result).__name__}")
    return drop_stray_links(result, allowed)


def _classify(exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, GuardViolation):
        return "guard_violation", exc.message
    if isinstance(exc, BlockedError):
        return "blocked", str(exc)
    if isinstance(exc, UnreachableError):
        return "unreachable", str(exc)
    message = f"{type(exc).__name__}: {str(exc)[:ERROR_TAIL]}"
    playwright = sys.modules.get("playwright.sync_api")  # loaded if the browser raised it
    if playwright and isinstance(exc, playwright.Error) and "net::ERR_" in str(exc):
        return "unreachable", message.splitlines()[0]
    return "script_error", (message + "\n" + traceback.format_exc()[-ERROR_TAIL:])[-ERROR_TAIL:]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="lynxlib.scripts.executor")
    parser.add_argument("--script", required=True)
    parser.add_argument("--site-url", required=True)
    parser.add_argument("--allowed", required=True)
    parser.add_argument("--mode", choices=["headless", "headed"], required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    configure_logging()
    try:
        text = json.dumps({"records": _scrape(args), "error": None}, default=str)
    except BaseException as e:
        kind, message = _classify(e)
        error = {"kind": kind, "message": message[:ERROR_TAIL]}
        text = json.dumps({"records": [], "error": error})
    sys.stderr.flush()
    partial = Path(f"{args.out}.part")
    partial.write_text(text, encoding="utf-8")
    partial.replace(args.out)  # the parent sees a whole result or none
    sys.stdin.read()  # until the parent kills this process, or dies


# --- parent --------------------------------------------------------------------------


def _child_env(settings: ScriptSettings) -> dict[str, str]:
    names = _ENV_WINDOWS if sys.platform == "win32" else _ENV_POSIX
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in names
        or k == "PLAYWRIGHT_BROWSERS_PATH"
        or (sys.platform != "win32" and k.startswith("LC_"))
    }
    for name in ScriptSettings.model_fields:
        env[name.upper()] = str(getattr(settings, name))
    env["PYTHONPATH"] = str(Path(lynxlib.__file__).resolve().parent.parent)
    env["PYTHONUTF8"] = "1"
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
) -> list[str]:
    return [
        *_screen(mode, settings, sys.platform, os.environ),
        sys.executable,
        "-P",  # nothing is imported from the working folder
        "-m",
        "lynxlib.scripts.executor",
        f"--script={script}",
        f"--site-url={site_url}",
        f"--allowed={','.join(allowed_domains)}",
        f"--mode={mode}",
        f"--out={out}",
    ]


def _kill_tree(child: subprocess.Popen[bytes]) -> None:
    """Kill the child and everything below it, and reap it."""
    if sys.platform == "win32":
        if child.poll() is None:  # once it is gone, its id finds nothing
            taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32/taskkill.exe")
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(
                    [str(taskkill), "/T", "/F", "/PID", str(child.pid)],
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
    else:  # the child leads a session of its own; its group outlives it
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
    child.kill()
    child.wait()


def _start(cmd: list[str], env: dict[str, str], cwd: str) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,  # its end tells the child that the parent is gone
            stdout=subprocess.DEVNULL,  # a script's prints
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError as e:
        raise ConfigError(f"cannot run {cmd[0]!r}: is it installed?") from e


def _drain(child: subprocess.Popen[bytes], tail: bytearray) -> None:
    assert child.stderr
    with child.stderr as pipe:
        while chunk := os.read(pipe.fileno(), 65536):
            tail += chunk
            del tail[: -STDERR_TAIL * 4]  # enough bytes for that many characters


def _supervise(
    child: subprocess.Popen[bytes], out: Path, limit: float, stop: threading.Event, tail: bytearray
) -> tuple[bool, int | None]:
    """Wait for a result, the limit or `stop`, then clear up: whether it timed out, and the
    exit code of a child that ended by itself."""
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
            stop.wait(_POLL_S)
        exit_code = child.poll()
        if sys.platform != "win32" and out.exists():
            # Its group can still be killed after it; a wrapper such as xvfb-run tidies up first.
            child.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(_EXIT_S)
    finally:
        _kill_tree(child)
        child.stdin.close()
        reader.join(2)  # a process that escaped the tree may still hold the pipe
    return timed_out, exit_code


_Answer = tuple[list[dict[str, Any]], str | None, str | None]  # records, error kind, error


def _result(out: Path, exit_code: int | None) -> _Answer:
    """What the child left."""
    try:
        if out.stat().st_size > MAX_RESULT_BYTES:
            return [], "script_error", f"result larger than {MAX_RESULT_BYTES} bytes"
        data = json.loads(out.read_text(encoding="utf-8"))
        records, error = data["records"], data["error"]
        if error:
            return [], str(error["kind"]), str(error["message"])[:ERROR_TAIL]
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise TypeError("records is not a list of dicts")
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
    # A killed process may hold its working folder a moment longer on Windows.
    with tempfile.TemporaryDirectory(prefix="lynx-exec-", ignore_cleanup_errors=True) as tmp:
        out = Path(tmp) / "out.json"
        cmd = _command(
            path,
            site_url=site_url,
            allowed_domains=allowed_domains,
            mode=mode,
            settings=settings,
            out=out,
        )
        child = _start(cmd, _child_env(settings), tmp)
        stop = threading.Event()
        # A thread of this script's own: scripts are long, and the default executor's are shared.
        thread = ThreadPoolExecutor(1, thread_name_prefix="lynx-script")
        try:
            waiting = asyncio.get_running_loop().run_in_executor(
                thread, _supervise, child, out, limit, stop, tail
            )
            timed_out, exit_code = await asyncio.shield(waiting)
        finally:
            stop.set()
            thread.shutdown()  # waits: killed and reaped before a cancellation goes on
        if timed_out:
            return done([], "timeout", f"timed out after {limit}s")
        return done(*await asyncio.to_thread(_result, out, exit_code))


if __name__ == "__main__":
    main()
