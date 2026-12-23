"""Fill the script template of a strategy from findings; values go in as repr() literals."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

from lynxlib.agent.findings import Findings
from lynxlib.agent.task import ScrapeTask
from lynxlib.core.log import get_logger

log = get_logger("agent")

PROVEN = frozenset(
    {
        ("api", "none"),
        ("api", "page_param"),
        ("api", "offset_param"),
        ("html", "none"),
        ("html", "page_param"),
        ("html", "offset_param"),
        ("html", "next_link"),
        ("browser", "none"),
        ("browser", "page_param"),
        ("browser", "load_more"),
        ("browser", "infinite_scroll"),
    }
)
TEMPLATES = Path(__file__).parent / "templates"
_KEY = re.compile(r"\{([^{}]+)\}")


def template_source(strategy: str) -> str:
    return (TEMPLATES / f"{strategy}.py.tmpl").read_text(encoding="utf-8")


def _split(url: str, base: str | None) -> tuple[str, dict[str, Any]]:
    """Absolute URL without its query, plus the query as a dict."""
    parts = urlsplit(urljoin(base, url) if base else url)
    # a repeated parameter is several values of one filter: level=entry&level=intern
    values: dict[str, list[str]] = {}
    for key, value in parse_qsl(parts.query):
        values.setdefault(key, []).append(value)
    query = {k: v[0] if len(v) == 1 else v for k, v in values.items()}
    return urlunsplit((*parts[:3], "", "")), query


def _config(f: Findings, task: ScrapeTask) -> dict[str, Any] | None:
    """Template config, or None when a required field is missing."""
    names = {field.name for field in task.fields}

    def of_task(mapping: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in mapping.items() if k in names and v}

    p = f.pagination
    if p.kind in ("page_param", "offset_param") and not p.param:
        return None
    cfg: dict[str, Any] = {
        "pagination": p.kind,
        "param": p.param,
        "start": p.start,
        "page_size": p.page_size,
        "many": [field.name for field in task.fields if field.many],
        "fixed": f.fixed_fields,
        "text_field": task.text_field,
        "schema_type": task.schema_type,
        "schema_fields": list(task.schema_fields),
        # a record's own page is read only for a task that keeps its text
        "detail_page": f.detail.page and task.text_field is not None,
        "detail_selector": f.detail.page_selector,
    }
    if f.strategy == "api":
        a = f.api
        if not (a.endpoint and a.title_key and (a.url_key or a.url_template)):
            return None
        endpoint, query = _split(a.endpoint, f.listing_url)
        detail_fields = of_task(f.detail.api_fields)
        cfg.update(
            endpoint=endpoint,
            query=query,
            method=a.method,
            body=a.post_body,
            in_body=p.in_body,
            items_path=a.items_path,
            title_key=a.title_key,
            url_key=a.url_key,
            url_template=a.url_template,
            template_keys=_KEY.findall(a.url_template or ""),
            fields=of_task(a.field_keys),
            headers=a.headers,
            token_url=a.token_url,
            form=a.form,
            detail_url=f.detail.api_url if detail_fields else None,
            detail_fields=detail_fields,
        )
        return cfg
    h = f.html
    if not f.listing_url or not (
        (h.embedded and f.strategy == "html")
        or (h.card_selector and h.title_selector and h.url_selector)
    ):
        return None
    listing, query = _split(f.listing_url, None)
    cfg.update(
        listing_url=listing,
        query=query,
        embedded=h.embedded,
        card_selector=h.card_selector,
        title_selector=h.title_selector,
        url_selector=h.url_selector,
        fields=of_task(h.field_selectors),
        detail=of_task(f.detail.field_selectors),
    )
    if f.strategy == "html":
        if p.kind == "next_link" and not p.next_selector:
            return None
        cfg["next_selector"] = p.next_selector
    else:
        if p.kind == "load_more" and not p.load_more_selector:
            return None
        cfg.update(load_more_selector=p.load_more_selector, frame_url_contains=h.frame_url_contains)
        if p.kind != "page_param":
            cfg.pop("query")
            cfg["listing_url"] = f.listing_url  # the query holds the site's filters
    return cfg


def render(f: Findings, task: ScrapeTask, *, slug: str, version: int) -> str | None:
    """Script source for proven strategy and pagination combinations, else None."""
    combo = (f.strategy, f.pagination.kind)
    if combo not in PROVEN or not f.allowed_domains:
        log.info("render.skipped", "No template for this combination", combo=combo)
        return None
    cfg = _config(f, task)
    if cfg is None:
        log.info("render.skipped", "Findings lack fields the template needs", combo=combo)
        return None
    assert f.strategy is not None
    meta = {
        "slug": slug,
        "version": version,
        "sdk": 1,
        "strategy": f.strategy,
        "allowed_domains": list(f.allowed_domains),
    }
    values = {"META": repr(meta), "CFG": repr(cfg)}
    return re.sub(r"@@(META|CFG)@@", lambda m: values[m.group(1)], template_source(f.strategy))
