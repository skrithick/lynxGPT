"""The sitemap file: a JSON list of the pages found so far."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import TypedDict

from lynxlib.core.log import get_logger
from lynxlib.crawl.rules import Relevance

log = get_logger("crawl")


class SitemapEntry(TypedDict):
    url: str
    title: str
    content_type: str  # "html" or "pdf"
    discovered_from: str | None
    relevance: Relevance
    status_code: int


def _set_aside(path: Path, content: bytes) -> Path:
    """Keep the file's content as `<name>.corrupt`, `.corrupt-2` and so on, never over an
    earlier copy; the newest copy serves again if it holds the same."""
    newest: Path | None = None
    copy = path.with_name(f"{path.name}.corrupt")
    number = 1
    while copy.exists():
        newest, number = copy, number + 1
        copy = path.with_name(f"{path.name}.corrupt-{number}")
    if newest is not None and newest.read_bytes() == content:
        return newest
    with copy.open("xb") as f:
        f.write(content)
    return copy


def read_sitemap(path: str | Path) -> list[SitemapEntry]:
    """The saved pages; none for a missing file.

    What cannot be used is set aside first, so that the next write does not destroy it: a file
    that cannot be parsed is moved and gives no pages, and one with entries without a URL is
    copied. An I/O error is raised: the pages may be there.
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, list):
            raise ValueError(f"expected a JSON list, got {type(data).__name__}")
    except (ValueError, RecursionError) as exc:
        aside = _set_aside(path, raw)
        path.unlink()
        log.warning(
            "crawl.sitemap_corrupt",
            "Could not read the sitemap; moved it aside and starting fresh",
            path=str(path),
            moved_to=str(aside),
            error=str(exc),
        )
        return []
    entries: list[SitemapEntry] = []
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]:
            entry: SitemapEntry = {
                "url": item["url"],
                "title": item.get("title", ""),
                "content_type": item.get("content_type", "html"),
                "discovered_from": item.get("discovered_from"),
                "relevance": item.get("relevance", "low"),
                "status_code": item.get("status_code", 200),
            }
            entries.append(entry)
    if len(entries) < len(data):
        log.warning(
            "crawl.sitemap_skipped",
            "Skipped sitemap entries without a URL; kept a copy of the file",
            path=str(path),
            copied_to=str(_set_aside(path, raw)),
            skipped=len(data) - len(entries),
        )
    return entries


def write_sitemap(path: str | Path, entries: Iterable[SitemapEntry]) -> None:
    """Replace the file in one step, so that a failure leaves the old one whole."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.tmp")
    try:
        with temp.open("w", encoding="utf-8") as f:
            json.dump(list(entries), f, indent=2, ensure_ascii=False)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)  # already gone unless writing failed
