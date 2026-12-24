"""What can be saved of a structured reply that was cut off."""

from __future__ import annotations

import pytest

from lynxlib.llm.partial import complete_items


@pytest.mark.parametrize(
    ("reply", "found"),
    [
        ('{"items": [{"n": 1}, {"n": 2}]}', [{"n": 1}, {"n": 2}]),
        ('{"items": [{"n": 1, "tags": ["a"]},\n {"n": 2, "tag', [{"n": 1, "tags": ["a"]}]),
        ('[{"n": 1}, 5, {"n": 2}', [{"n": 1}, {"n": 2}]),
        ('Here it is: [{"n": 1}] Anything else?', [{"n": 1}]),
        ("no list", []),
        ("[", []),
        ("", []),
        ("[" * 100_000, []),
    ],
    ids=["whole", "cut", "other-values", "prose", "none", "open", "empty", "deep"],
)
def test_complete_items(reply: str, found: list[dict[str, object]]) -> None:
    assert list(complete_items(reply)) == found
