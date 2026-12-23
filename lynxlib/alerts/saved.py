"""A person's saved searches: the filters of a record type, and words for its title."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import ColumnElement, and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.accounts.models import User
from lynxlib.alerts.models import SavedSearch
from lynxlib.alerts.settings import AlertSettings
from lynxlib.core.clock import Clock
from lynxlib.core.errors import NotFound, ValidationFailed
from lynxlib.db import Database
from lynxlib.documents.text import storable
from lynxlib.search.filters import FilterSet
from lynxlib.search.queries import SearchType

MAX_TITLE_WORDS = 20
MAX_WORD_CHARS = 100
MAX_FILTER_CHARS = 4000
ENROLLED = (SavedSearch.active.is_(True), SavedSearch.email_enabled.is_(True))


class SavedSearchIn(BaseModel):
    """What a person may set. What is left out keeps its value in an update."""

    model_config = ConfigDict(extra="forbid")
    filters: dict[str, Any] | None = None
    title_words: list[str] | None = None
    active: bool | None = None
    email_enabled: bool | None = None
    inapp_enabled: bool | None = None


def parse_filters(filter_set: FilterSet, raw: Mapping[str, Any]) -> dict[str, Any]:
    """A saved search's filters, parsed. A name the record type does not have is refused:
    ignoring it, as a search does, would widen what gets mailed."""
    if unknown := sorted(set(raw) - {f.name for f in filter_set.filters}):
        raise ValidationFailed(f"unknown filters: {', '.join(unknown)[:200]}")
    parsed = filter_set.parse(raw)
    if parsed.pop("include_inactive", False):
        raise ValidationFailed("a saved search cannot include records that are no longer listed")
    return parsed


def match_condition(
    search: SearchType, filters: Mapping[str, Any], words: Sequence[str]
) -> ColumnElement[bool]:
    """Active records that pass every filter and, with words, have one of them in the title."""
    if not filters and not words:  # it would match every record
        raise ValidationFailed("no filter and no title word")
    parsed = parse_filters(search.filters, filters)
    if set(filters) - set(parsed) - {"include_inactive"}:  # stored, but no longer says anything
        raise ValidationFailed("a stored filter has no value any more")
    parts = search.filters.where(parsed, search.kind.model)
    if words:
        title = func.lower(search.table.c[search.title])
        parts.append(or_(*(func.strpos(title, func.lower(w)) > 0 for w in words)))
    return and_(*parts)


def _as_json(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError


def _kept_filters(filter_set: FilterSet, raw: Mapping[str, Any]) -> dict[str, Any]:
    """The filters that say something, as they were sent, in a form that JSONB holds."""
    parsed = parse_filters(filter_set, raw)
    try:
        text = json.dumps(
            {name: raw[name] for name in parsed},
            default=_as_json,
            allow_nan=False,
            ensure_ascii=False,
        )
    except (TypeError, ValueError):
        raise ValidationFailed("a filter holds a value that cannot be stored") from None
    if len(text) > MAX_FILTER_CHARS or storable(text) != text or "\\u0000" in text:
        raise ValidationFailed("the filters are too large or hold unreadable characters")
    kept: dict[str, Any] = json.loads(text)
    return kept


def _words(items: Sequence[str]) -> list[str]:
    seen: dict[str, str] = {}
    for raw in items:
        if storable(raw) != raw:
            raise ValidationFailed("a title word holds unreadable characters")
        if word := " ".join(raw.split()):
            if len(word) > MAX_WORD_CHARS:
                raise ValidationFailed(f"a title word is at most {MAX_WORD_CHARS} characters")
            seen.setdefault(word.casefold(), word)
    if len(seen) > MAX_TITLE_WORDS:
        raise ValidationFailed(f"at most {MAX_TITLE_WORDS} title words")
    return list(seen.values())


def _changes(filter_set: FilterSet, data: Mapping[str, Any]) -> dict[str, Any]:
    """The column values that `data` sets; a flag sent as null is left as it is."""
    try:
        given = SavedSearchIn.model_validate(data).model_dump(exclude_unset=True)
    except ValidationError as exc:
        where = sorted({str(e["loc"][0]) for e in exc.errors() if e["loc"]})
        raise ValidationFailed(f"invalid saved search: {', '.join(where)[:200]}") from None
    if "filters" in given:
        given["filters"] = _kept_filters(filter_set, given["filters"] or {})
    if "title_words" in given:
        given["title_words"] = _words(given["title_words"] or [])
    return {name: value for name, value in given.items() if value is not None}


def _check_matches_something(row: SavedSearch) -> None:
    if not row.filters and not row.title_words:
        raise ValidationFailed("a saved search needs at least one filter or title word")


def _as_dict(row: SavedSearch) -> dict[str, Any]:
    return {
        "id": row.id,
        "filters": dict(row.filters),
        "title_words": list(row.title_words),
        "active": row.active,
        "email_enabled": row.email_enabled,
        "inapp_enabled": row.inapp_enabled,
        "created_at": row.created_at,
    }


async def list_saved(db: Database, user_id: int) -> list[dict[str, Any]]:
    async with db.read() as s:
        rows = await s.scalars(
            select(SavedSearch).where(SavedSearch.user_id == user_id).order_by(SavedSearch.id)
        )
        return [_as_dict(row) for row in rows]


async def create_saved(
    db: Database,
    filter_set: FilterSet,
    clock: Clock,
    settings: AlertSettings,
    user_id: int,
    data: Mapping[str, Any],
) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "filters": {},
        "title_words": [],
        "active": True,
        "email_enabled": True,
        "inapp_enabled": False,
    }
    row = SavedSearch(
        user_id=user_id, created_at=clock.now(), **defaults | _changes(filter_set, data)
    )
    _check_matches_something(row)
    async with db.session() as s, s.begin():
        # The lock makes one person's creations wait for each other, so the limit holds.
        owner = select(User.id).where(User.id == user_id).with_for_update(key_share=True)
        if await s.scalar(owner) is None:
            raise NotFound("no such user")
        mine = select(func.count()).select_from(SavedSearch).where(SavedSearch.user_id == user_id)
        if (await s.scalar(mine) or 0) >= settings.saved_searches_max:
            raise ValidationFailed(f"at most {settings.saved_searches_max} saved searches")
        s.add(row)
        await s.flush()
        return _as_dict(row)


async def _own(s: AsyncSession, user_id: int, saved_id: int) -> SavedSearch:
    """The person's saved search, locked: what is checked about it still holds when written."""
    row = None
    if 0 < saved_id < 2**31:  # the database would refuse to compare anything else
        row = await s.scalar(
            select(SavedSearch)
            .where(SavedSearch.id == saved_id, SavedSearch.user_id == user_id)
            .with_for_update()
        )
    if row is None:
        raise NotFound("saved search not found")
    return row


async def update_saved(
    db: Database,
    filter_set: FilterSet,
    user_id: int,
    saved_id: int,
    data: Mapping[str, Any],
) -> dict[str, Any]:
    changes = _changes(filter_set, data)
    async with db.session() as s, s.begin():
        row = await _own(s, user_id, saved_id)
        for name, value in changes.items():
            setattr(row, name, value)
        _check_matches_something(row)
        await s.flush()
        return _as_dict(row)


async def delete_saved(db: Database, user_id: int, saved_id: int) -> None:
    async with db.session() as s, s.begin():
        row = await _own(s, user_id, saved_id)
        await s.execute(delete(SavedSearch).where(SavedSearch.id == row.id))
