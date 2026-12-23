"""Running a model's tool calls, and searching and picking: one call to a model writes the
searches, a second picks which of the records they return to show, and says why."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import chain, zip_longest
from typing import Any

from fastapi.encoders import jsonable_encoder

from lynxlib.cache import Cache
from lynxlib.core.errors import LynxError
from lynxlib.core.log import get_logger
from lynxlib.documents.text import storable
from lynxlib.llm import LLMClient, Message, Purpose, ToolCall, ToolSpec
from lynxlib.llm.tools import Tool, ToolResult
from lynxlib.search.queries import SearchType

log = get_logger("chat")

MAX_PARALLEL_CALLS = 3
_SHOW = ToolSpec(
    "show",
    "Show the best matching candidates to the user, most relevant first.",
    {
        "type": "object",
        "properties": {
            "refs": {"type": "array", "items": {"type": "integer"}},
            "explanation": {
                "type": "string",
                "description": "One or two sentences on why these fit",
            },
        },
        "required": ["refs", "explanation"],
    },
)


def _error(message: str) -> ToolResult:
    content = json.dumps({"error": message}, separators=(",", ":"), ensure_ascii=False)
    return ToolResult(content, error=message)


async def run_tools(
    calls: Sequence[ToolCall], tools: Sequence[Tool], *, together: bool = True
) -> list[ToolResult]:
    """Run one response's tool calls; every call gets a result, in call order. Never raises.

    `together=False` runs them one after another, for tools that share one database connection.
    """
    by_name = {t.spec.name: t for t in tools}

    async def run(call: ToolCall) -> ToolResult:
        tool = by_name.get(call.name)
        if tool is None:
            return _error(f"unknown tool '{call.name}'")
        arguments: object = call.arguments  # a model can send anything
        if not isinstance(arguments, Mapping):
            return _error("arguments must be an object")
        try:
            return await tool.run(call.arguments)
        except Exception as exc:
            log.error("tool.failed", "Tool crashed", tool=call.name, error=repr(exc))
            return _error("the tool failed; try a different query")

    todo = calls[:MAX_PARALLEL_CALLS]
    if together:
        results = list(await asyncio.gather(*(run(c) for c in todo)))
    else:
        results = [await run(c) for c in todo]
    extra = _error(f"at most {MAX_PARALLEL_CALLS} tool calls run per response")
    return results + [extra] * (len(calls) - len(todo))


# --- search and pick ------------------------------------------------------------------------------


@dataclass(frozen=True)
class PickPrompts:
    """The app's wording."""

    search: str  # how to write the searches for a request: several, in one response
    pick: str  # which candidates to show; it asks for the `show` tool with their refs
    no_result: str = "I could not find matching results."
    closest: str = "No exact fit, so these are the closest matches."
    failed: str = "The search is not working right now. Please try again in a moment."


@dataclass(slots=True)
class PickResult:
    items: list[dict[str, Any]]  # the records as the search returns them, as JSON values
    has_more: bool
    explanation: str


def _candidates(st: SearchType, columns: Sequence[str], items: Sequence[Mapping[str, Any]]) -> str:
    """The title, the snippet and `columns` of each, where not empty. Numbered instead of the
    long ids: less to read and write, and refs can't be mistyped."""
    out = []
    for ref, item in enumerate(items, 1):
        shown = {n: item[n] for n in dict.fromkeys((st.title, *columns))}
        shown = {n: v.date() if isinstance(v, datetime) else v for n, v in shown.items()}
        shown["snippet"] = " ".join((item.get("snippet") or "").split())
        out.append({"ref": ref, **{n: v for n, v in shown.items() if v not in (None, "", [])}})
    return json.dumps(jsonable_encoder(out), separators=(",", ":"), ensure_ascii=False)


def _picked(refs: Sequence[Any], ids: Sequence[str]) -> list[str]:
    out = [
        ids[int(r) - 1]
        for r in refs
        if isinstance(r, int | float) and not isinstance(r, bool) and 1 <= r <= len(ids)
    ]
    return list(dict.fromkeys(out))


async def _search_and_pick(
    llm: LLMClient,
    prompts: PickPrompts,
    st: SearchType,
    columns: Sequence[str],
    searches: Sequence[Tool],
    query: str,
    limit: int,
    together: bool,
) -> tuple[PickResult, bool]:
    """The result, and whether it came about without a failure."""
    first = await llm.generate(
        [Message("system", prompts.search), Message("user", query)],
        purpose=Purpose.CHAT,
        tools=[t.spec for t in searches],
    )
    if not first.tool_calls:
        said = storable(first.text).strip()  # a decline; silence is a failure
        whole = first.finish_reason not in ("length", "content_filter")
        return PickResult([], False, said or prompts.no_result), bool(said) and whole
    results = await run_tools(first.tool_calls, searches, together=together)
    ran = results[:MAX_PARALLEL_CALLS]
    sound = not any(r.error for r in ran)
    # alternate between the searches, so the top of each comes first if the model picks nothing
    ranked = chain.from_iterable(zip_longest(*(r.items for r in results)))
    seen = {item["id"]: item for item in ranked if item is not None}
    if not seen:
        said = prompts.failed if all(r.error for r in ran) else prompts.no_result
        return PickResult([], False, said), sound

    ids = list(seen)
    shown: list[str] = []
    explanation = ""
    picked = False  # the model chose, be it nothing
    try:
        listed = _candidates(st, columns, list(seen.values()))
        pick = await llm.generate(
            [
                Message("system", prompts.pick),
                Message("user", f"Request: {query}\n\nCandidates: {listed}"),
            ],
            purpose=Purpose.CHAT,
            tools=(_SHOW,),
        )
    except LynxError as exc:  # the searches worked, so still show what they found
        log.warning("pick.failed", "Could not rank the results", error=exc.message)
    else:
        show = next((c for c in pick.tool_calls if c.name == _SHOW.name), None)
        args = show.arguments if show is not None else None
        if isinstance(args, Mapping) and isinstance(refs := args.get("refs"), list):
            shown = _picked(refs, ids)
            picked = bool(shown) or not refs
            explanation = storable(str(args.get("explanation") or "")).strip()
    if not shown:
        shown, explanation = ids, prompts.closest
    shown = shown[:limit]
    most = max(r.total for r in results)
    items = [{k: v for k, v in seen[i].items() if k != "snippet"} for i in shown]
    result = PickResult(jsonable_encoder(items), max(len(seen), most) > len(shown), explanation)
    return result, sound and picked


async def search_and_pick(
    llm: LLMClient,
    cache: Cache,
    *,
    prompts: PickPrompts,
    search_type: SearchType,
    search_tools: Callable[..., Sequence[Tool]],
    query: str,
    forced_filters: Mapping[str, Any] | None = None,
    exclude_ids: Sequence[str] = (),
    limit: int,
    ttl_s: float,
    candidate_columns: Sequence[str] = (),
    together: bool = True,
) -> PickResult:
    """Search for `query` and pick at most `limit` of what the searches return.

    `search_tools` is `lynxlib.search.tools.search_tools` with all but the search type,
    `forced_filters` and `exclude_ids` bound, by name. The searching model is offered those of
    its tools that take a `query`. `forced_filters` go onto every search and `exclude_ids` are
    left out.

    The picking model is shown each record's title and snippet; `candidate_columns` names what
    else it needs, of the search type's `summary` and "site".

    The answer is cached for `ttl_s` seconds, unless a search or the pick failed, or the model
    neither searched nor said anything. `together` is as for `run_tools`.
    """
    returned = {search_type.title, *search_type.summary, "site"}
    if unknown := [c for c in candidate_columns if c not in returned]:
        raise ValueError(f"candidate_columns: no search returns {', '.join(unknown)}")
    llm.ensure_ready()
    query = storable(query)
    excluded = sorted(set(exclude_ids))
    made = search_tools(search_type, forced_filters=forced_filters, exclude_ids=excluded)
    searches = [t for t in made if "query" in t.spec.parameters["properties"]]
    made_from = [
        " ".join(query.lower().split()),
        search_type.table.name,
        search_type.filters.parse(forced_filters or {}),
        excluded,
        limit,
        list(candidate_columns),
        llm.model_name,
        llm.embed_id,
        asdict(prompts),
        [asdict(t.spec) for t in searches],
    ]
    digest = hashlib.sha256(json.dumps(made_from, sort_keys=True, default=str).encode())
    key = cache.key("pick", digest.hexdigest())
    if ttl_s > 0 and (stored := await cache.get_json(key)) is not None:
        await cache.count("cache_hit:pick")
        return PickResult(**stored)
    result, keep = await _search_and_pick(
        llm, prompts, search_type, candidate_columns, searches, query, limit, together
    )
    await cache.count("cache_miss:pick")
    if keep:
        await cache.set_json(key, asdict(result), ttl_s, local=True)
    return result
