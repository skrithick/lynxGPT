"""The dashboards and alerts in docs/monitoring ask only for what the code still reports."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parents[1]
CODE = "\n".join(
    path.read_text(encoding="utf-8")
    for folder in ("lynxlib", "nitt", "jobs")
    for path in (ROOT / folder).rglob("*.py")
)
SERVER = (ROOT / "server.py").read_text(encoding="utf-8")
DASHBOARDS = sorted((ROOT / "docs" / "monitoring").glob("*.json"))
# Made up of a name and an ending: `boards_ok`, `model_ms`, or a table's name.
BUILT = re.compile(r"db_\w+|\w+_ms")


def queries(spec: dict[str, Any]) -> list[str]:
    return [
        query["spec"]["plugin"]["spec"]["query"]
        for panel in spec["panels"].values()
        for query in panel["spec"].get("queries", [])
    ]


def check(sql: str) -> None:
    for event in re.findall(r"'((?:[a-z_]+)\.(?:[a-z_]+))'", sql):
        assert f'"{event}"' in CODE + SERVER, event
    for name in re.findall(r"attributes->>'(\w+)'", sql):
        named = re.search(rf"\b{name}\b\"?\s*[=:]|\"{name}\"", CODE)
        assert named or BUILT.fullmatch(name) or f'__tablename__ = "{name}"' in CODE, name


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda path: path.stem)
def test_a_dashboard_holds_together(path: Path) -> None:
    spec = json.loads(path.read_text(encoding="utf-8"))["spec"]
    placed = [
        item["content"]["$ref"].removeprefix("#/spec/panels/")
        for layout in spec["layouts"]
        for item in layout["spec"]["items"]
    ]
    assert sorted(placed) == sorted(spec["panels"])
    for sql in queries(spec):
        check(sql)


def test_the_alerts_ask_for_what_is_there() -> None:
    page = (ROOT / "docs" / "monitoring.md").read_text(encoding="utf-8")
    alerts = re.findall(r"```sql\n(.*?)```", page, re.DOTALL)
    assert len(alerts) == 10  # as many as the free plan allows
    for sql in alerts:
        check(sql)
