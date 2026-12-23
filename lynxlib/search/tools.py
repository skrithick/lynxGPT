"""The searches as tools for a model. A tool never raises: a failure is its answer."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any

from lynxlib.core.clock import Clock
from lynxlib.core.errors import ValidationFailed
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.llm import LLMClient, ToolSpec
from lynxlib.llm.tools import Tool, ToolResult
from lynxlib.search import queries
from lynxlib.search.queries import SearchPage, SearchType
from lynxlib.search.settings import SearchSettings

log = get_logger("search")

SORTS: tuple[queries.Sort, ...] = ("relevance", "newest")
CHANGE_KINDS = ("added", "updated", "removed")
MAX_DAYS = 90
_NOUN = re.compile(r"[a-z][a-z0-9_]{0,40}")


def _json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str, ensure_ascii=False)


def _error(message: str) -> ToolResult:
    return ToolResult(_json({"error": message}), error=message)


def _shown(value: Any) -> Any:
    """A time or a date as the model reads it: the day."""
    if isinstance(value, datetime):
        value = value.date()
    return value.isoformat() if isinstance(value, date) else value


def _compact(st: SearchType, item: Mapping[str, Any]) -> dict[str, Any]:
    """A record as the model sees it: its id, title and summary, and a snippet of its text."""
    out = {name: _shown(item[name]) for name in dict.fromkeys(("id", st.title, *st.summary))}
    if st.body is not None:
        out["snippet"] = " ".join((item.get("snippet") or "").split())
    return out


def _argument(args: Mapping[str, Any], key: str, *, required: bool = False) -> str:
    value = args.get(key)
    if value is not None and not isinstance(value, str):
        raise ValidationFailed(f"'{key}' must be text")
    value = (value or "").strip()
    if required and not value:
        raise ValidationFailed(f"'{key}' is required")
    return value


def _tool(
    name: str,
    description: str,
    properties: Mapping[str, Any],
    required: Sequence[str],
    answer: Callable[[Mapping[str, Any]], Awaitable[ToolResult]],
) -> Tool:
    async def run(args: object) -> ToolResult:
        if not isinstance(args, Mapping):  # a model can send anything
            return _error("arguments must be an object")
        try:
            return await answer(args)
        except ValidationFailed as exc:  # the caller's mistake, which it can put right
            return _error(exc.message)
        except Exception as exc:  # anything else may say what the model should not read
            log.error("tool.failed", "Tool crashed", tool=name, error=repr(exc))
            return _error("the tool failed; try a different query")

    parameters = {"type": "object", "properties": dict(properties), "required": list(required)}
    return Tool(ToolSpec(name, description, parameters), run)


def search_tools(
    st: SearchType,
    settings: SearchSettings,
    *,
    noun: str,
    db: Database,
    llm: LLMClient,
    clock: Clock,
    forced_filters: Mapping[str, Any] | None = None,
    exclude_ids: Sequence[str] = (),
    omit: Sequence[str] = (),
) -> list[Tool]:
    """`search_<noun>s`, `semantic_search`, `get_<noun>` and `recent_changes`.

    `noun` names one record, such as "listing", and takes an "s" for more. `forced_filters`
    override the model's in both searches, and `exclude_ids` are left out of them. `omit` names
    the filters the model may not set; `forced_filters` still may. A forced filter that is
    unknown or holds no value is a `ValueError`: the search would otherwise go unrestricted.
    """
    if not _NOUN.fullmatch(noun):
        raise ValueError(f"noun must be a lowercase word, not {noun!r}")
    plural = f"{noun}s"
    known = st.filters.json_schema()["properties"]
    if unknown := sorted(set(omit) - set(known)):
        raise ValueError(f"omit: no filter named {', '.join(unknown)}")
    forced: dict[str, Any] = {}
    for name, value in (forced_filters or {}).items():
        parsed = st.filters.parse({name: value})
        if name not in parsed:
            raise ValueError(f"forced_filters: '{name}' is no filter, or holds no value")
        forced.update(parsed)
    excluded = tuple(exclude_ids)
    offered = st.filters.json_schema(omit)["properties"]
    limit, snippet = settings.chat_result_limit, settings.chat_snippet_chars

    def wanted(args: Mapping[str, Any]) -> dict[str, Any]:
        own = {k: v for k, v in args.items() if k not in omit}
        return {**st.filters.parse(own), **forced}

    def found(page: SearchPage) -> ToolResult:
        records = [_compact(st, item) for item in page.items]
        return ToolResult(
            _json({"total": page.total, plural: records}),
            ids=[r["id"] for r in records],
            count=len(records),
            total=page.total,
            items=page.items,
        )

    async def by_keyword(args: Mapping[str, Any]) -> ToolResult:
        query = _argument(args, "query")
        sort = args.get("sort") or "relevance"
        if sort not in SORTS:
            raise ValidationFailed(f"'sort' must be one of {', '.join(SORTS)}")
        page = await queries.keyword_search(
            db,
            st,
            query,
            wanted(args),
            sort=sort,
            limit=limit,
            exclude_ids=excluded,
            snippet_chars=snippet,
        )
        return found(page)

    async def by_meaning(args: Mapping[str, Any]) -> ToolResult:
        query = _argument(args, "query", required=True)
        try:
            page = await queries.semantic_search(
                db,
                llm,
                st,
                query,
                wanted(args),
                limit=limit,
                exclude_ids=excluded,
                snippet_chars=snippet,
            )
        except queries.SemanticUnavailable as exc:
            why = getattr(exc.__cause__, "message", exc.message)  # the log may say more
            log.warning("tool.semantic_unavailable", "Semantic search failed", error=why)
            return _error(f"Semantic search is unavailable right now; use search_{plural} instead.")
        return found(page)

    async def one(args: Mapping[str, Any]) -> ToolResult:
        record = await queries.get_record(
            db,
            st,
            _argument(args, "id", required=True),
            changes_limit=3,
            text_max=settings.diff_text_max,
        )
        if record is None:
            return _error(f"no {noun} with that id")
        if st.body is not None:  # more of the text than a search shows
            record["snippet"] = (record[st.body] or "")[: snippet * 4]
        out = _compact(st, record)
        out.update({name: _shown(record[name]) for name in st.detail})
        out["changes"] = [
            {"kind": c["kind"], "at": _shown(c["created_at"])} for c in record["changes"]
        ]
        return ToolResult(_json(out), ids=[record["id"]], count=1)

    async def changed(args: Mapping[str, Any]) -> ToolResult:
        kind = _argument(args, "kind")
        if kind and kind not in CHANGE_KINDS:
            raise ValidationFailed(f"'kind' must be one of {', '.join(CHANGE_KINDS)}")
        days = args.get("days")
        if days is not None and (isinstance(days, bool) or not isinstance(days, int) or days < 1):
            raise ValidationFailed("'days' must be a positive integer")
        rows = await queries.recent_changes(
            db,
            st,
            kind=kind or None,
            site=_argument(args, "site") or None,
            since=clock.now() - timedelta(days=min(days or 7, MAX_DAYS)),
            limit=limit,
            text_max=settings.diff_text_max,
        )
        names = [n for n in dict.fromkeys((st.title, *st.summary)) if n != "id"]
        out = [
            {
                f"{noun}_id": r["record_id"],
                "kind": r["kind"],
                **{n: _shown(r[n]) for n in names},
                "at": _shown(r["created_at"]),
            }
            for r in rows
        ]
        return ToolResult(
            _json({"changes": out}), ids=[r["record_id"] for r in rows], count=len(rows)
        )

    text = {"type": "string"}
    return [
        _tool(
            f"search_{plural}",
            f"Keyword search over {plural} (typo tolerant). Empty query lists the newest {plural}.",
            {
                "query": {**text, "description": "Keywords"},
                "sort": {**text, "enum": list(SORTS)},
                **offered,
            },
            ["query"],
            by_keyword,
        ),
        _tool(
            "semantic_search",
            "Meaning-based search; use for vague or descriptive requests.",
            {"query": {**text, "description": "Natural-language description"}, **offered},
            ["query"],
            by_meaning,
        ),
        _tool(f"get_{noun}", f"Full details of one {noun} by id.", {"id": text}, ["id"], one),
        _tool(
            "recent_changes",
            f"{plural.capitalize()} recently added, updated or removed.",
            {
                "kind": {**text, "enum": list(CHANGE_KINDS)},
                "site": {**text, "description": "Site slug"},
                "days": {
                    "type": "integer",
                    "description": f"Look back this many days (max {MAX_DAYS})",
                },
            },
            [],
            changed,
        ),
    ]
