"""Filters as data: one definition each drives model tools, query parameters and SQL."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import BigInteger, ColumnElement, and_, false, func, literal, select

from lynxlib.core.errors import ValidationFailed
from lynxlib.documents.text import storable
from lynxlib.records.mixins import RecordMixin

if TYPE_CHECKING:
    from lynxlib.search.local import View

Kind = Literal["str", "str_list", "names", "bool", "int", "date"]
Clause = Callable[[Any], ColumnElement[bool] | None]
# The set of matching records in a local index, or None where the value limits nothing.
LocalClause = Callable[[Any, "View"], int | None]

# More than a person or a model would ask for, and few enough to make one query of.
MAX_LIST = 100
# Arguments of the search tools, and the filter that is built in.
_TAKEN = ("include_inactive", "query", "sort")


@dataclass(frozen=True, slots=True)
class FilterDef:
    """One filter. `clause` turns a parsed value of `kind` into an SQL condition, `local` into a
    set of a local index (`search.local`). A filter needs the one that its search uses.

    "names" is a list like "str_list", but only ever repeated: a comma belongs to the name.
    `read` checks or converts a value further, before it is used or saved. It raises `ValueError`
    with what the value must be ("one of a, b"), and None leaves the filter out.
    """

    name: str
    kind: Kind
    description: str
    clause: Clause | None = None
    local: LocalClause | None = None
    read: Callable[[Any], Any] | None = None


# --- clause builders ------------------------------------------------------------------------------


def _number(value: Any) -> Any:
    """An integer goes as a bigint, so one outside the column's range is compared, not refused."""
    if isinstance(value, int) and not isinstance(value, bool):
        return literal(value, BigInteger)
    return value


def _first(cols: tuple[Any, ...]) -> Any:
    return func.coalesce(*cols)


def contains(col: Any) -> Clause:
    """The text holds the value, ignoring case."""

    def clause(value: str) -> ColumnElement[bool]:
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        condition: ColumnElement[bool] = col.ilike(f"%{escaped}%", escape="\\")
        return condition

    return clause


def letters_contains(col: Any) -> Clause:
    """As `contains`, comparing the letters a to z only: "full time" finds "FULL_TIME"."""

    def clause(value: str) -> ColumnElement[bool]:
        letters = re.sub(r"[^a-z]", "", value.lower())
        if not letters:  # nothing to compare, which would otherwise find everything
            return false()
        flat = func.regexp_replace(func.lower(col), "[^a-z]", "", "g")
        return flat.like(f"%{letters}%")

    return clause


def has_all(array_col: Any) -> Clause:
    """The array holds every one of the values, ignoring case."""

    def clause(values: list[str]) -> ColumnElement[bool]:
        held = func.unnest(array_col).column_valued("held")
        return and_(
            *(select(literal(1)).where(func.lower(held) == v.lower()).exists() for v in values)
        )

    return clause


def at_least(*cols: Any) -> Clause:
    """The first of the columns that is not empty is the value or more."""

    def clause(value: int) -> ColumnElement[bool]:
        condition: ColumnElement[bool] = _first(cols) >= _number(value)
        return condition

    return clause


def since(*cols: Any) -> Clause:
    """The first of the columns that is not empty is on the date or later.

    A date means its midnight in UTC (see `FilterSet.parse`).
    """

    def clause(value: datetime) -> ColumnElement[bool]:
        condition: ColumnElement[bool] = _first(cols) >= value
        return condition

    return clause


def equals(col: Any, transform: Callable[[Any], Any] | None = None) -> Clause:
    """The column is the value, or what `transform` makes of it."""

    def clause(value: Any) -> ColumnElement[bool]:
        wanted = transform(value) if transform else value
        condition: ColumnElement[bool] = (
            col.is_(wanted) if isinstance(wanted, bool) else col == _number(wanted)
        )
        return condition

    return clause


# --- reading values -------------------------------------------------------------------------------

_JSON_TYPES: dict[Kind, dict[str, Any]] = {
    "str": {"type": "string"},
    "str_list": {"type": "array", "items": {"type": "string"}},
    "names": {"type": "array", "items": {"type": "string"}},
    "bool": {"type": "boolean"},
    "int": {"type": "integer"},
    "date": {"type": "string", "format": "date"},
}
_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}
_INT_RANGE = range(-(2**63), 2**63)


def _bad(name: str, what: str) -> ValidationFailed:
    return ValidationFailed(f"filter '{name}' must be {what}")


def _text(name: str, value: str) -> str:
    if storable(value) != value:
        raise _bad(name, "text without null characters or broken characters")
    return value.strip()


def _integer(name: str, value: Any) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise _bad(name, "an integer")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise _bad(name, "an integer") from None
    if number not in _INT_RANGE:
        raise _bad(name, "a smaller integer")
    return number


def _moment(name: str, value: Any) -> datetime:
    """A time as given, one without a zone taken as UTC; a date, or text, as midnight UTC."""
    try:
        if isinstance(value, datetime):
            return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)
        day = value if isinstance(value, date) else date.fromisoformat(str(value).strip()[:10])
    except (ValueError, OverflowError):
        raise _bad(name, "an ISO date (YYYY-MM-DD)") from None
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _coerce(f: FilterDef, value: Any) -> Any:
    """The value as the clause takes it, or None where it says nothing."""
    name = f.name
    if f.kind == "str":
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            raise _bad(name, "text")
        try:
            return _text(name, str(value)) or None
        except ValueError:  # a number with too many digits to write out
            raise _bad(name, "text") from None
    if f.kind in ("str_list", "names"):
        parts = value
        if isinstance(value, str):
            parts = value.split(",") if f.kind == "str_list" else [value]
        if not isinstance(parts, list | tuple) or not all(isinstance(p, str) for p in parts):
            raise _bad(name, "a list of text values")
        if len(parts) > MAX_LIST:
            raise _bad(name, f"a list of at most {MAX_LIST} values")
        return [t for p in parts if (t := _text(name, p))] or None
    if f.kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
            return value.strip().lower() in _TRUE
        raise _bad(name, "true or false")
    if f.kind == "int":
        return _integer(name, value)
    return _moment(name, value)


_INCLUDE_INACTIVE = FilterDef(
    "include_inactive",
    "bool",
    "Also include records that are no longer listed",
    lambda _value: None,  # `FilterSet.where` leaves them out unless this is true
)


class FilterSet:
    """A record type's filters, and `include_inactive`."""

    def __init__(self, filters: Iterable[FilterDef]) -> None:
        own = tuple(filters)
        names = [f.name for f in own]
        if taken := sorted({n for n in names if n in _TAKEN or names.count(n) > 1}):
            raise ValueError(f"filter names taken: {', '.join(taken)}")
        self.filters: tuple[FilterDef, ...] = (*own, _INCLUDE_INACTIVE)

    def json_schema(self, omit: Iterable[str] = ()) -> dict[str, Any]:
        """A JSON schema object; its `properties` go into a tool's parameters."""
        left_out = set(omit)
        return {
            "type": "object",
            "properties": {
                f.name: {**_JSON_TYPES[f.kind], "description": f.description}
                for f in self.filters
                if f.name not in left_out
            },
        }

    def parse(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        """Check and convert the known filters; unknown names and empty values are ignored."""
        out: dict[str, Any] = {}
        for f in self.filters:
            value = raw.get(f.name)
            if value is None or (isinstance(value, str | list) and not value):
                continue
            value = _coerce(f, value)
            if value is not None and f.read is not None:
                try:
                    value = f.read(value)
                except ValueError as exc:
                    raise _bad(f.name, str(exc)) from None
            if value is not None:
                out[f.name] = value
        return out

    def from_query(self, getlist: Callable[[str], list[str]]) -> dict[str, Any]:
        """Filters from query parameters; `getlist` gives the values under one name.

        A list is the parameter repeated, or comma-separated unless its kind is "names".
        """
        raw: dict[str, Any] = {}
        for f in self.filters:
            if values := getlist(f.name):
                if f.kind == "names":
                    raw[f.name] = values
                else:
                    raw[f.name] = ",".join(values) if f.kind == "str_list" else values[-1]
        return self.parse(raw)

    def where(
        self, filters: Mapping[str, Any], model: type[RecordMixin]
    ) -> list[ColumnElement[bool]]:
        """SQL conditions for parsed filters on `model`, active records only unless asked."""
        out: list[ColumnElement[bool]] = []
        if not filters.get("include_inactive"):
            out.append(model.is_active.is_(True))
        for f in self.filters:
            if f.name not in filters:
                continue
            if f.clause is None:  # leaving it out would widen the search
                raise ValueError(f"filter '{f.name}' has no SQL clause")
            if (condition := f.clause(filters[f.name])) is not None:
                out.append(condition)
        return out

    def is_narrowed(self, filters: Mapping[str, Any]) -> bool:
        """Whether anything beyond the usual "active only" applies."""
        return any(k != "include_inactive" for k in filters) or bool(
            filters.get("include_inactive")
        )
