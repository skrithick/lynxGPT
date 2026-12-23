"""What one kind of record is, and its ids, hashes and diffs."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, cast
from urllib.parse import unquote, urlsplit, urlunsplit

from sqlalchemy import Select, Table, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.documents.parsers import clean_list, clean_text
from lynxlib.documents.text import storable
from lynxlib.records.mixins import ChangeMixin, RecordMixin

_TRACKING = frozenset(
    {
        "gclid", "fbclid", "msclkid", "mc_cid", "mc_eid", "_ga", "_gl", "ref", "referrer",
        "source", "src", "trk", "trackingid", "gh_src", "lever-source", "lever-origin",
    }
)  # fmt: skip
_DEFAULT_PORTS = {"http": ":80", "https": ":443"}
_WS = re.compile(r"\s+")


class InvalidRecord(ValueError):
    """Raw record rejected; `reason` is a short machine code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RecordTypeError(Exception):
    """`normalize` returned the wrong columns: a fault in the record type, not in a record."""


@dataclass(frozen=True)
class RecordType:
    """Everything that is particular to one kind of record.

    `normalize(raw, defaults, now)` turns a scraped record into column values, the same columns
    every time, or raises `InvalidRecord`. Among them are `id` (see `record_id`), `content_hash`
    (of whatever should cause a row to be written again) and `extra`. `defaults` holds the site's
    `name`, `slug` and `url`.

    `content_fields` are the columns compared and logged when a row changes; `fill_once` are
    written only while empty. `embed_text` gives the text to embed for a row's columns.
    `in_scope` returns why a record is left out, or None to keep it.
    """

    model: type[RecordMixin]
    change_model: type[ChangeMixin]
    content_fields: tuple[str, ...]
    fill_once: tuple[str, ...]
    normalize: Callable[[Mapping[str, Any], Mapping[str, str], datetime], dict[str, Any]]
    embed_text: Callable[[Mapping[str, Any]], str]
    in_scope: Callable[[Mapping[str, Any]], str | None] | None = None

    def __post_init__(self) -> None:
        for name, fields in (
            ("content_fields", self.content_fields),
            ("fill_once", self.fill_once),
        ):
            if unknown := [f for f in fields if f not in self.table.c]:
                raise ValueError(f"{name}: {self.table.name} has no column {', '.join(unknown)}")
        if both := sorted(set(self.content_fields) & set(self.fill_once)):
            raise ValueError(f"in both content_fields and fill_once: {', '.join(both)}")

    @property
    def table(self) -> Table:
        return cast("Table", cast("Any", self.model).__table__)


def _storable(value: Any, *, finite: bool = False) -> Any:
    """Without what the database refuses: NULs, lone surrogates and, with `finite`, numbers that
    are not finite."""
    if isinstance(value, str):
        return storable(value)
    if finite and isinstance(value, float | Decimal) and not math.isfinite(value):
        return None
    if isinstance(value, Mapping):
        return {_storable(k): _storable(v, finite=finite) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_storable(v, finite=finite) for v in value]
    return value


def normalized(
    kind: RecordType, raw: object, defaults: Mapping[str, str], now: datetime
) -> dict[str, Any]:
    """A scraped record's column values, fit to be stored."""
    if not isinstance(raw, Mapping):
        raise InvalidRecord("not_a_dict")
    # Numbers that are not finite reach `normalize`, which may read them as text.
    values = kind.normalize(_storable(raw), defaults, now)
    _check_columns(kind, values)
    return {column: _storable(value, finite=True) for column, value in values.items()}


def _check_columns(kind: RecordType, values: object) -> None:
    if not isinstance(values, Mapping):
        raise RecordTypeError(f"normalize must return a mapping, not {type(values).__name__}")
    needed = ("id", "content_hash", "extra", *kind.content_fields, *kind.fill_once)
    if missing := [c for c in needed if c not in values]:
        raise RecordTypeError(f"normalize left out: {', '.join(missing)}")
    if unknown := [str(c) for c in values if c not in kind.table.c]:
        raise RecordTypeError(f"{kind.table.name} has no column {', '.join(unknown)}")


# --- ids and hashes -------------------------------------------------------------------------------


def _is_tracking(part: str) -> bool:
    name, _, value = part.partition("=")
    key = unquote(name).lower()
    # page=8: where the record sat in the listing, which moves as others come and go
    return key.startswith("utm_") or key in _TRACKING or (key == "page" and value.isdigit())


def _url_key(url: str) -> str | None:
    """The URL with a lowercase host, no tracking parameters and a sorted query; None unless it
    is a readable web address."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return None
    scheme = p.scheme.lower()
    netloc = p.netloc.lower()
    if scheme not in _DEFAULT_PORTS or not netloc:
        return None
    netloc = netloc.removesuffix(_DEFAULT_PORTS[scheme])
    parts = [q for q in p.query.split("&") if q and not _is_tracking(q)]
    parts.sort(key=lambda q: q.partition("=")[0])
    return urlunsplit((scheme, netloc, p.path or "/", "&".join(parts), ""))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def record_id(url: str | None, *fallback: str) -> str:
    """A stable 32-character id from the URL, else from the `fallback` values."""
    key = _url_key(url) if url else None
    if key is not None:
        return _sha(f"u:{key}")[:32]
    if not fallback:
        raise ValueError("a record without a web address needs fallback values for its id")
    return _sha("t:" + "|".join(_WS.sub(" ", f).strip().casefold() for f in fallback))[:32]


def content_hash(values: Mapping[str, Any]) -> str:
    return _sha(json.dumps(values, sort_keys=True, ensure_ascii=False, default=str))


def embed_hash_of(text: str) -> str:
    """Stored in `embed_hash` for the text that was embedded."""
    return _sha(text)[:32]


# --- diffs ----------------------------------------------------------------------------------------


def _shown(value: Any, max_text: int) -> Any:
    """A value as the change log holds it."""
    if isinstance(value, str):
        return f"{value[:max_text]}…" if len(value) > max_text else value
    return (
        value
        if value is None or isinstance(value, bool | int | float | list | dict)
        else str(value)
    )


def diff_values(
    fields: Sequence[str], old: Mapping[str, Any], new: Mapping[str, Any], max_text: int
) -> dict[str, dict[str, Any]]:
    """The fields that differ, as {field: {"old", "new"}}.

    Text is compared without markup and spacing, and lists without order or case.
    """
    out: dict[str, dict[str, Any]] = {}
    for field in fields:
        o, n = old.get(field), new.get(field)
        if isinstance(o, list) or isinstance(n, list):
            o, n = clean_list(o), clean_list(n)
            if {v.casefold() for v in o} == {v.casefold() for v in n}:
                continue
        else:
            if isinstance(o, str | None) and isinstance(n, str | None):
                o, n = clean_text(o), clean_text(n)
            if o == n:
                continue
        out[field] = {"old": _shown(o, max_text), "new": _shown(n, max_text)}
    return out


# --- what `sync` and the embedding share ----------------------------------------------------------


async def lock_table(session: AsyncSession, table: Table) -> None:
    """One writer of a record table at a time, until the transaction ends."""
    key = func.hashtext(f"lynxlib.records:{table.fullname}")
    await session.execute(select(func.pg_advisory_xact_lock(key)))


def embeddable(table: Table) -> Select[Any]:
    """Every column of a row but its vector, and `no_vector` in its place."""
    columns = [c for c in table.c if c.name != "embedding"]
    return select(*columns, table.c.embedding.is_(None).label("no_vector"))
