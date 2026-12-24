"""Static AST guard for scraper scripts, many of them written by a model.

The first of two barriers: names and attributes are checked before a script runs, against a
list of what is allowed. The second is the audit hook of `barrier`, in the child.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from string import Formatter
from typing import Any

from lynxlib.core.errors import LynxError
from lynxlib.fetch.urls import registrable_domain
from lynxlib.scripts.allowed import ALLOWED_ATTRS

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
_HOST = re.compile(r"(?=.{4,253}$)[a-z0-9-]+(\.[a-z0-9-]+)+")
_FILE_URL = re.compile(r"\s*(view-source:)?file:[/\\]", re.IGNORECASE)
# Methods whose argument at this place is JavaScript for the browser, never a format string.
_JAVASCRIPT = {
    "evaluate": 0,
    "evaluate_all": 0,
    "wait_for_function": 0,
    "eval_on_selector": 1,
    "eval_on_selector_all": 1,
}


def _reaches_private(text: str) -> bool:
    """Whether `text.format(...)` could read a private attribute or key.

    `"{0._x}"` and `"{0[_x]}"` do so where no Attribute node shows it. Where `str.format`
    fails or cannot be given the object, as with most JavaScript, nothing is read.
    """
    try:
        parts = list(Formatter().parse(text))
    except ValueError:  # `format` fails on it too, and hands nothing out
        return False
    for _, field, spec, _ in parts:
        if field is None:
            continue
        first = re.split(r"[.\[]", field, maxsplit=1)[0]
        if first and not (first.isdecimal() or first.isidentifier()):
            return False  # no argument can be named so: `format` stops here
        if re.search(r"[.\[]_", field) or _reaches_private(spec or ""):
            return True
    return False


def _javascript(tree: ast.AST) -> Iterator[ast.AST]:
    """The string literals handed straight to the browser, and the parts of its f-strings."""
    for node in ast.walk(tree):
        match node:
            case ast.Call(func=ast.Attribute(attr=method), args=args) if method in _JAVASCRIPT:
                at = _JAVASCRIPT[method]
                match args[at : at + 1]:
                    case [ast.Constant() as text]:
                        yield text
                    case [ast.JoinedStr(values=parts)]:  # not what its expressions hold
                        yield from (p for p in parts if isinstance(p, ast.Constant))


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


def _attribute(name: str, line: int) -> list[str]:
    if name in ALLOWED_ATTRS:
        return []
    return [f"line {line}: attribute not allowed: {name}"]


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
                else alias.name not in ALLOWED_ATTRS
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


def _check_node(node: ast.AST, javascript: set[ast.AST], out: list[str]) -> None:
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
        case ast.Attribute(attr=name, ctx=use):
            out.extend(_attribute(name, line))
            if not isinstance(use, ast.Load):
                out.append(f"line {line}: assigning to an attribute is not allowed: {name}")
        case ast.MatchClass(patterns=positional, kwd_attrs=names):
            if positional:  # reads whatever `__match_args__` of the class names
                out.append(f"line {line}: positional class patterns are not allowed; use name=")
            for name in names:  # attributes, given as plain strings
                out.extend(_attribute(name, line))
        case ast.Call():
            _check_call(node, out)
        case ast.Constant(value=str(text)):
            if node not in javascript and _reaches_private(text):
                out.append(f"line {line}: format string reaching a private attribute")
            if _FILE_URL.match(text):
                out.append(f"line {line}: file URL not allowed")


def _check_call(node: ast.Call, out: list[str]) -> None:
    line, func = node.lineno, node.func
    match func:
        case ast.Name(id="type"):
            if len(node.args) != 1 or node.keywords or isinstance(node.args[0], ast.Starred):
                out.append(f"line {line}: type() takes one argument here; classes are not allowed")
        case ast.Attribute(attr=method):
            if any(k.arg is None for k in node.keywords):
                out.append(f"line {line}: ** arguments are not allowed in a call of .{method}()")
            if method != "_replace":
                out.extend(
                    f"line {line}: argument not allowed: {k.arg}"
                    for k in node.keywords
                    if k.arg in ("path", "executable_path")  # files a browser reads or writes
                )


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


def _meta(tree: ast.Module) -> dict[str, Any] | None:
    """The literal META of a script that passed the other checks."""
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign | ast.AnnAssign):
            tgt = stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target
            if isinstance(tgt, ast.Name) and tgt.id == "META" and stmt.value is not None:
                meta: dict[str, Any] = ast.literal_eval(stmt.value)
                return meta
    return None


def _check_hosts(tree: ast.Module, out: list[str]) -> None:
    """Refuse domains that open a whole public suffix, or that are no host name.

    shortcut: a host that rents names out ("github.io") passes; refuse those too once
    `registrable_domain` knows the private part of the suffix list.
    """
    for host in (_meta(tree) or {}).get("allowed_domains") or ():
        # Under a public suffix ("com", "co.in"), any name is a domain of its own.
        below = f"x.{host}"
        if not (_HOST.fullmatch(host) and registrable_domain(below) != below):
            out.append(f"META allowed_domains: not a site's host name: {host!r}")


def check_source(source: str, *, check_hosts: bool = False) -> list[str]:
    """Violation messages for a scraper script; empty means it passes.

    `check_hosts` is for a script whose writer chose the `allowed_domains` it is run with: each
    must be the host name of a site, not "com" or an address.
    """
    if len(source.encode("utf-8", "replace")) > MAX_SOURCE_BYTES:
        return [f"source larger than {MAX_SOURCE_BYTES} bytes"]
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        return [f"syntax error: {e}"]
    out: list[str] = []
    try:
        javascript = set(_javascript(tree))
        for node in ast.walk(tree):
            _check_node(node, javascript, out)
    except RecursionError:
        return ["source nested too deeply"]
    _check_top_level(tree, out)
    if check_hosts and not out:
        _check_hosts(tree, out)
    return out


def ensure_safe(source: str) -> None:
    violations = check_source(source)
    if violations:
        raise GuardViolation(violations)


def read_meta(source: str) -> dict[str, Any]:
    """The literal META dict of a script that passes the guard."""
    ensure_safe(source)
    meta = _meta(ast.parse(source))
    if meta is None:
        raise GuardViolation(["META not found"])
    return meta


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
