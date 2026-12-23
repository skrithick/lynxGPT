"""Static AST guard for scraper scripts, many of them written by a model.

A safety net against a careless or confused script, not a sandbox: what protects the secrets
is that the child process is given none.
"""

from __future__ import annotations

import ast
import re
from typing import Any

from lynxlib.core.errors import LynxError

MAX_SOURCE_BYTES = 60_000
KIT = "lynxlib.scripts"
KIT_NAMES = frozenset(
    {"BlockedError", "Context", "FetchError", "HttpError", "Response", "UnreachableError"}
)
ALLOWED_IMPORTS = frozenset({"json", "re", "urllib.parse", "bs4", KIT, "typing", "__future__"})
FORBIDDEN_NAMES = frozenset(
    [
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "input",
        "breakpoint",
        "exit",
        "quit",
        "help",
        "memoryview",
    ]
)
FORBIDDEN_ATTRS = frozenset(
    [
        # frames, and the way from them to other globals
        "f_back",
        "f_builtins",
        "f_code",
        "f_globals",
        "f_locals",
        "f_trace",
        "gi_frame",
        "gi_code",
        "cr_frame",
        "ag_frame",
        "tb_frame",
        "tb_next",
        # modules reached through other modules, and code run from strings
        "api",  # `soup.css.api` is the soupsieve module
        "builtins",
        "importlib",
        "modules",
        "os",
        "subprocess",
        "sys",
        "system",
        "popen",
        "ForwardRef",
        "get_type_hints",
        # a browser can start programs and move files
        "browser_type",
        "connect",
        "connect_over_cdp",
        "launch",
        "launch_persistent_context",
        "launch_server",
        "new_cdp_session",
        "save_as",
        "set_files",
        "set_input_files",
    ]
)
_PUBLIC_UNDERSCORED = frozenset({"__name__", "_asdict", "_fields", "_replace"})  # namedtuples
FORBIDDEN_NODES: tuple[type[ast.AST], ...] = (
    ast.ClassDef,
    ast.AsyncFunctionDef,
    ast.Await,
    ast.AsyncFor,
    ast.AsyncWith,
    ast.Global,
    ast.Nonlocal,
)
META_KEYS = ("slug", "version", "sdk", "strategy", "allowed_domains")
# `"{0._x}".format(...)` and `"{0[_x]}"` read attributes that no Attribute node shows.
_FORMAT_PRIVATE = re.compile(r"\{[^{}]*[.\[]_")
_FILE_URL = re.compile(r"\s*(view-source:)?file:", re.IGNORECASE)


class GuardViolation(LynxError):
    code = "guard_violation"

    def __init__(self, violations: list[str]) -> None:
        super().__init__("guard violation: " + "; ".join(violations))
        self.violations = violations


def _literal(node: ast.AST) -> tuple[bool, Any]:
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False, None


def _forbidden_attr(name: str) -> bool:
    return name in FORBIDDEN_ATTRS or (name.startswith("_") and name not in _PUBLIC_UNDERSCORED)


def _check_import(node: ast.Import | ast.ImportFrom, out: list[str]) -> None:
    if isinstance(node, ast.Import):
        mods = [a.name for a in node.names]
    elif node.level or not node.module:
        out.append(f"line {node.lineno}: relative import not allowed")
        return
    else:
        mods = [node.module]
        for alias in node.names:
            if (
                alias.name not in KIT_NAMES
                if node.module == KIT
                else alias.name == "*" or _forbidden_attr(alias.name)
            ):
                out.append(f"line {node.lineno}: import not allowed: {node.module}.{alias.name}")
    out.extend(
        f"line {node.lineno}: import not allowed: {m}" for m in mods if m not in ALLOWED_IMPORTS
    )


def _bound_names(node: ast.AST) -> list[str | None]:
    """The names a node binds that are not `Name` nodes."""
    match node:
        case ast.alias():
            return [node.asname]
        case ast.FunctionDef() | ast.ExceptHandler() | ast.MatchAs() | ast.MatchStar():
            return [node.name]
        case ast.MatchMapping():
            return [node.rest]
        case ast.arg():
            return [node.arg]
    return []


def _check_node(node: ast.AST, out: list[str]) -> None:
    line = getattr(node, "lineno", 0)
    out.extend(
        f"line {line}: name not allowed: {name}"
        for name in _bound_names(node)
        if name and name.startswith("__")
    )
    match node:
        case ast.Import() | ast.ImportFrom():
            _check_import(node, out)
        case _ if isinstance(node, FORBIDDEN_NODES):
            out.append(f"line {line}: {type(node).__name__} not allowed")
        case ast.Name(id=name):
            if name in FORBIDDEN_NAMES or (name.startswith("__") and name != "__name__"):
                out.append(f"line {line}: name not allowed: {name}")
        case ast.Attribute(attr=name):
            if _forbidden_attr(name):
                out.append(f"line {line}: attribute not allowed: {name}")
        case ast.MatchClass(kwd_attrs=names):  # reads attributes, given as plain strings
            out.extend(
                f"line {line}: attribute not allowed: {n}" for n in names if _forbidden_attr(n)
            )
        case ast.Call(func=func, keywords=keywords):
            if not (isinstance(func, ast.Attribute) and func.attr == "_replace"):
                out.extend(
                    f"line {line}: argument not allowed: {k.arg}"
                    for k in keywords
                    if k.arg in ("path", "executable_path")  # files the browser reads or writes
                )
        case ast.Constant(value=str(text)):
            if _FORMAT_PRIVATE.search(text):
                out.append(f"line {line}: format string reaching a private attribute")
            if _FILE_URL.match(text):
                out.append(f"line {line}: file URL not allowed")


def _check_meta(value: ast.AST, out: list[str]) -> None:
    ok, meta = _literal(value)
    if not ok or not isinstance(meta, dict):
        out.append("META must be a dict literal")
        return
    missing = [k for k in META_KEYS if k not in meta]
    if missing:
        out.append(f"META missing keys: {', '.join(missing)}")
    if "sdk" in meta and (meta["sdk"] != 1 or isinstance(meta["sdk"], bool)):
        out.append("META sdk must equal 1")
    doms = meta.get("allowed_domains")
    if "allowed_domains" in meta and not (
        isinstance(doms, list) and doms and all(isinstance(d, str) for d in doms)
    ):
        out.append("META allowed_domains must be a non-empty list of strings")


def _check_top_level(tree: ast.Module, out: list[str]) -> None:
    metas = 0
    scrapes: list[ast.FunctionDef] = []
    for i, stmt in enumerate(tree.body):
        if isinstance(stmt, ast.Import | ast.ImportFrom):
            continue
        if (
            i == 0
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        if isinstance(stmt, ast.FunctionDef):
            if stmt.name == "scrape":
                scrapes.append(stmt)
            continue
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        if not isinstance(target, ast.Name) or value is None:
            out.append(f"line {stmt.lineno}: top level may only hold imports, constants, functions")
            continue
        if target.id == "META":
            metas += 1
            _check_meta(value, out)
        elif target.id == "scrape":
            out.append(f"line {stmt.lineno}: scrape must be a function")
        elif not _literal(value)[0]:
            out.append(f"line {stmt.lineno}: constant {target.id} must be a literal")
    if metas != 1:
        out.append(f"expected exactly one META assignment, found {metas}")
    if len(scrapes) != 1:
        out.append(f"expected exactly one scrape function, found {len(scrapes)}")
    elif len(scrapes[0].args.posonlyargs) + len(scrapes[0].args.args) != 1:
        out.append("scrape must take exactly one positional parameter")


def check_source(source: str) -> list[str]:
    """Violation messages for a scraper script; empty means it passes."""
    if len(source.encode("utf-8", "replace")) > MAX_SOURCE_BYTES:
        return [f"source larger than {MAX_SOURCE_BYTES} bytes"]
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        return [f"syntax error: {e}"]
    out: list[str] = []
    for node in ast.walk(tree):
        _check_node(node, out)
    _check_top_level(tree, out)
    return out


def ensure_safe(source: str) -> None:
    violations = check_source(source)
    if violations:
        raise GuardViolation(violations)


def read_meta(source: str) -> dict[str, Any]:
    """The literal META dict of a script that passes the guard."""
    ensure_safe(source)
    for stmt in ast.parse(source).body:
        if isinstance(stmt, ast.Assign | ast.AnnAssign):
            tgt = stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target
            if isinstance(tgt, ast.Name) and tgt.id == "META" and stmt.value is not None:
                meta: dict[str, Any] = ast.literal_eval(stmt.value)
                return meta
    raise GuardViolation(["META not found"])


def pin_meta(source: str, **values: Any) -> str:
    """Rewrite the literal META dict with `values` (e.g. the stored slug and version).

    Returns the source unchanged when it doesn't parse or has no literal META; the guard
    reports those cases.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return source
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "META"
            and stmt.end_lineno is not None
        ):
            ok, meta = _literal(stmt.value)
            if not ok or not isinstance(meta, dict):
                return source
            lines = source.splitlines(keepends=True)
            pinned = {**meta, **values}
            head, tail = lines[: stmt.lineno - 1], lines[stmt.end_lineno :]
            return "".join([*head, f"META = {pinned!r}\n", *tail])
    return source
