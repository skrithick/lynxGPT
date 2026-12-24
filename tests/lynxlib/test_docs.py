"""The pages written for AI tools stay in step with the code: what they name exists."""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

import pytest

from lynxlib.deps import Settings

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / "AGENTS.md"
PAGES = [
    ENTRY,
    ROOT / "README.md",
    *sorted((ROOT / "docs").glob("*.md")),
    *sorted((ROOT / "docs/lynxlib").glob("*.md")),
]
_CODE = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"\]\(([^)#]+)\)")
_FILE = re.compile(r"`((?:lynxlib|tests|migrations)/[\w./]+)`")

by_page = pytest.mark.parametrize("page", PAGES, ids=lambda p: p.stem)


@by_page
def test_examples_import_what_exists(page: Path) -> None:
    for code in _CODE.findall(page.read_text(encoding="utf-8")):
        for node in ast.walk(ast.parse(code)):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("lynxlib"):
                module = importlib.import_module(str(node.module))
                missing = [a.name for a in node.names if not hasattr(module, a.name)]
                # `from lynxlib.chat import store` names a module.
                for name in missing:
                    importlib.import_module(f"{node.module}.{name}")


@by_page
def test_links_and_files_exist(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    links = [page.parent / link for link in _LINK.findall(text) if "://" not in link]
    files = [ROOT / name for name in _FILE.findall(text)]
    assert [str(p) for p in links + files if not p.exists()] == []


def test_every_block_is_in_the_entry_page() -> None:
    blocks = {p.parent.name for p in (ROOT / "lynxlib").glob("*/__init__.py")}
    named = set(re.findall(r"`lynxlib\.(\w+)`", ENTRY.read_text(encoding="utf-8")))
    assert blocks <= named


def test_the_settings_page_lists_every_setting() -> None:
    text = (ROOT / "docs" / "lynxlib" / "settings.md").read_text(encoding="utf-8")
    listed = re.findall(r"^\| `([A-Z0-9_]+)` \|", text, re.MULTILINE)
    assert sorted(listed) == sorted(name.upper() for name in Settings.model_fields)
