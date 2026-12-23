from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "lynxlib"

# What an app may import, besides itself (docs/guidelines.md, section 1)
APPS = ("nitt", "jobs")
FOR_APPS = {"lynxlib", "fastapi", "starlette", "pydantic", "sqlalchemy", "bs4"}
# The library does the work of these
NOT_FOR_APPS = {"urllib.request", "http.client", "socket", "smtplib", "subprocess"}


# Paths and keys that Workday and Phenom themselves serve, which their readers must send as is
WIRE_LITERALS = {
    "agent/platforms.py": (
        '"/jobs"',
        '"eagerLoadRefineSearch.data.jobs"',
        '"/job/{jobId}/{title_slug}"',
    ),
}


def _library_files() -> list[Path]:
    files = list(LIB.rglob("*.py"))
    assert files, f"no library files under {LIB}"
    return files


def test_library_imports_no_app() -> None:
    for path in _library_files():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not {n.split(".")[0] for n in names} & {"nitt", "jobs", "server"}, path


def test_library_has_no_app_terms() -> None:
    term = re.compile(r"nitt|\bjobs?\b|\bnotices?\b", re.IGNORECASE)
    for path in _library_files():
        text = path.read_text(encoding="utf-8")
        for literal in WIRE_LITERALS.get(path.relative_to(LIB).as_posix(), ()):
            text = text.replace(literal, '""', 1)
        assert not term.search(text), path


def _refused(source: str, app: str) -> list[str]:
    """What a module of `app` imports and may not."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [(a.name, "") for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [(str(node.module), a.name) for a in node.names]
        else:
            continue
        for module, name in names:
            root = module.partition(".")[0]
            known = root in FOR_APPS or root == app or root in sys.stdlib_module_names
            private = root == "lynxlib" and any(
                part.startswith("_") for part in [*module.split("."), name]
            )
            if not known or private or {module, f"{module}.{name}"} & NOT_FOR_APPS:
                out.append(f"{module}.{name}".rstrip("."))
    return out


def test_apps_import_only_the_library() -> None:
    assert list((ROOT / "nitt").rglob("*.py")), "the NITT app is not where it is looked for"
    for app in APPS:
        for path in (ROOT / app).rglob("*.py"):
            assert _refused(path.read_text(encoding="utf-8"), app) == [], path


def test_what_an_app_may_not_import() -> None:
    fine = "import json\nfrom lynxlib.db import Base\nfrom nitt.models import X\nfrom . import y\n"
    assert _refused(fine, "nitt") == []
    for line in (
        "import openai",
        "import httpx",
        "from jobs.models import Job",
        "from urllib import request",
        "import urllib.request",
        "from lynxlib.search.queries import _SIMPLE",
    ):
        assert len(_refused(line, "nitt")) == 1, line
