"""What runs in the child process (`python -m lynxlib.scripts.child`): one script.

The script is checked, given cut-down builtins and imports, and run behind `barrier`. Its
result goes to a file; then the child waits to be killed, so that everything it started is
still below it. It ends itself, group and all, once its stdin ends: the parent is gone.
"""

from __future__ import annotations

import argparse
import builtins
import contextlib
import importlib
import json
import os
import signal
import sys
import threading
import traceback
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, cast

from lynxlib.core.log import configure_logging
from lynxlib.fetch import BlockedError, UnreachableError, is_allowed_host
from lynxlib.scripts import barrier
from lynxlib.scripts.context import Context
from lynxlib.scripts.guard import ALLOWED_IMPORTS, FORBIDDEN_NAMES, GuardViolation, ensure_safe
from lynxlib.scripts.settings import ScriptSettings

ERROR_KINDS = frozenset({"guard_violation", "blocked", "unreachable", "script_error"})
ERROR_TAIL = 2000
MAX_RECORDS = 50_000
STRAY_RATIO = 0.1  # off-host records dropped silently up to this share
# Names that lead out of an allowed module, or run text as code.
_WITHHELD = frozenset({"ForwardRef", "evaluate_forward_ref", "get_type_hints"})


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


def _type_of(value: object) -> Any:
    """`type` for scripts: what a value is, never a way to make classes or library objects."""
    cls = type(value)
    if issubclass(cls, type):
        return _type_of
    if cls.__module__ == "builtins" or issubclass(cls, BaseException):
        return cls
    return type(cls.__name__, (), {})  # the name, without the class's constructor


def load_script(source: str, filename: str) -> dict[str, Any]:
    """Execute a script with cut-down builtins and imports. It does not check the source."""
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
    safe["type"] = _type_of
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


def _scrape(args: argparse.Namespace) -> dict[str, Any]:
    script = Path(args.script)
    source = script.read_text(encoding="utf-8")
    ensure_safe(source)
    allowed = [d for d in args.allowed.split(",") if d]
    mode = cast("Literal['headless', 'headed']", args.mode)
    with contextlib.suppress(ImportError):  # loaded now rather than behind the barrier
        import playwright.sync_api  # noqa: F401
    settings = ScriptSettings()
    known = json.loads(Path(args.known).read_text(encoding="utf-8")) if args.known else {}
    with Context(args.site_url, allowed, mode, settings, proxy=args.proxy, **known) as ctx:
        barrier.arm(
            writable=Path.cwd(),
            script=script,
            domains=allowed,
            private_hosts=settings.sdk_private_hosts,
            proxy_port=int(args.proxy.rpartition(":")[2]),
        )
        result = load_script(source, args.script)["scrape"](ctx)
    if not isinstance(result, list) or not all(isinstance(r, dict) for r in result):
        raise TypeError(f"scrape() must return list[dict], got {type(result).__name__}")
    if len(result) > MAX_RECORDS:
        raise ValueError(f"scrape() returned more than {MAX_RECORDS} records")
    return {
        "records": drop_stray_links(result, allowed),
        "error": None,
        "complete": ctx.complete,
        "details": ctx.details,
        "details_failed": ctx.details_failed,
    }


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


def _failed(kind: str, message: str) -> str:
    error = {"kind": kind, "message": message[:ERROR_TAIL]}
    return json.dumps({"records": [], "error": error})


def _answer(args: argparse.Namespace) -> str:
    try:
        text = json.dumps(_scrape(args), default=str)
    except BaseException as e:
        text = _failed(*_classify(e))
    refused = barrier.refusal()  # also when the script caught it
    return _failed("guard_violation", refused) if refused else text


def _end_with_parent() -> None:
    """End this process and its group as soon as stdin ends."""
    held = os.dup(0)
    # Away from the standard handle: on Windows, loading a library or starting a program can
    # hang while another thread waits to read it.
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)

    def watch() -> None:
        while os.read(held, 1024):
            pass
        if sys.platform != "win32":  # on Windows the parent's container takes the rest
            os.killpg(os.getpgrp(), signal.SIGKILL)
        os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="lynxlib.scripts.child")
    parser.add_argument("--script", required=True)
    parser.add_argument("--site-url", required=True)
    parser.add_argument("--allowed", required=True)
    parser.add_argument("--mode", choices=["headless", "headed"], required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--proxy", required=True)  # host:port, for the browser
    parser.add_argument("--known")  # a JSON file with the context's `known` and `known_key`
    args = parser.parse_args(argv)
    _end_with_parent()
    configure_logging()
    text = _answer(args)
    sys.stderr.flush()
    partial = Path(f"{args.out}.part")
    partial.write_text(text, encoding="utf-8")
    partial.replace(args.out)  # the parent sees a whole result or none
    threading.Event().wait()  # until killed, by the parent or by `_end_with_parent`


if __name__ == "__main__":
    main()
