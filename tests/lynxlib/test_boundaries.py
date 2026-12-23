from __future__ import annotations

import ast
import re
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "lynxlib"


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
