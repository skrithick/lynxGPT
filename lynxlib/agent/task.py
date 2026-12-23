"""What an app wants scraped from a site."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from lynxlib.agent.findings import Findings


@dataclass(frozen=True)
class Field:
    name: str  # key in the scraped record
    keys: tuple[str, ...] = ()  # API names to recognise it by, lowercase
    many: bool = False  # a list of texts, such as skills


@dataclass(frozen=True)
class ScrapeTask:
    noun: str  # "listing"; used in prompts, plural given by `plural`
    plural: str
    fields: tuple[Field, ...]  # besides `title` and `url`, which every record has
    title_keys: tuple[str, ...]
    url_keys: tuple[str, ...]
    text_field: str | None = None  # the field that holds a detail page's full text
    schema_type: str = ""  # schema.org type and properties for `ctx.page_description`
    schema_fields: tuple[str, ...] = ()
    rules: str = ""  # added to the model's instructions
    recipe: Callable[[str], Findings | None] | None = None  # by URL, before exploring
    review: Callable[[list[dict[str, Any]]], list[str]] | None = None  # notes, never a rejection
