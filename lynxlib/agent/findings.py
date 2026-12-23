"""What was learned about a site."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, create_model

from lynxlib.llm.types import ToolSpec

if TYPE_CHECKING:
    from lynxlib.agent.task import ScrapeTask

Strategy = Literal["api", "html", "browser"]
PaginationKind = Literal[
    "none", "page_param", "offset_param", "next_link", "load_more", "infinite_scroll"
]
EarlyStop = Literal["login_required", "captcha", "pdf_only", "no_listings"]
VERIFY_MISSING = "pagination_verified (call verify_pagination)"


class ApiFindings(BaseModel):
    endpoint: str | None = None
    method: Literal["GET", "POST"] = "GET"
    items_path: str = ""
    post_body: dict[str, Any] | None = None
    title_key: str | None = None
    url_key: str | None = None
    url_template: str | None = None
    # per field: a path, several paths to join, or a format such as "{min}-{max} years"
    field_keys: dict[str, Any] = Field(default_factory=dict)
    # Set by site recipes only; the model has no way to record these.
    headers: dict[str, str] = Field(default_factory=dict)
    token_url: str | None = None  # GET this first and send its access_token as a Bearer token
    form: bool = False  # send post_body form-encoded


class HtmlFindings(BaseModel):
    card_selector: str | None = None
    title_selector: str | None = None
    url_selector: str | None = None
    field_selectors: dict[str, str] = Field(default_factory=dict)
    frame_url_contains: str | None = None
    # records embedded as JSON in the page HTML instead of as cards:
    # marker, items_path, title_key, url_template ({key} and {title_slug}), fields
    embedded: dict[str, Any] | None = None


class PaginationFindings(BaseModel):
    kind: PaginationKind | None = None
    param: str | None = None
    start: int = 1
    page_size: int | None = None
    in_body: bool = False
    next_selector: str | None = None
    load_more_selector: str | None = None
    verified: bool = False
    first_page_count: int | None = None
    evidence: str | None = None


class DetailFindings(BaseModel):
    adds_fields: list[str] = Field(default_factory=list)
    field_selectors: dict[str, str] = Field(default_factory=dict)
    # Set by site recipes and platform readers only. Each reads a record's full text.
    page: bool = False  # the record's own page (see Context.page_description)
    page_selector: str | None = None  # where on that page, when the default guess is wrong
    api_url: str | None = None  # or a JSON endpoint per record, with {key}s from the list item
    api_fields: dict[str, Any] = Field(default_factory=dict)


class Findings(BaseModel):
    fixed_fields: dict[str, str] = Field(default_factory=dict)  # recipes: true of every record
    strategy: Strategy | None = None
    listing_url: str | None = None
    allowed_domains: list[str] = Field(default_factory=list)
    displayed_count: int | None = None  # how many records the site says it lists
    api: ApiFindings = Field(default_factory=ApiFindings)
    html: HtmlFindings = Field(default_factory=HtmlFindings)
    pagination: PaginationFindings = Field(default_factory=PaginationFindings)
    detail: DetailFindings = Field(default_factory=DetailFindings)
    browser_actions: list[str] = Field(default_factory=list)
    notes: str = ""
    sample: str = ""
    early_stop: EarlyStop | None = None

    def missing(self) -> list[str]:
        """What is still required before the exploration may finish."""
        if self.early_stop:
            return []
        out: list[str] = []
        if not self.strategy:
            out.append("strategy")
        if not self.listing_url:
            out.append("listing_url")
        if not self.allowed_domains:
            out.append("allowed_domains")
        p = self.pagination
        if p.kind is None:
            out.append("pagination_kind")
        elif p.kind != "none" and not p.verified:
            out.append(VERIFY_MISSING)
        if self.strategy == "api":
            if not self.api.endpoint:
                out.append("api_endpoint")
            if not self.api.title_key:
                out.append("api_title_key")
            if not (self.api.url_key or self.api.url_template):
                out.append("api_url_key or api_url_template")
        elif self.strategy in ("html", "browser") and not self.html.embedded:
            for name in ("card_selector", "title_selector", "url_selector"):
                if getattr(self.html, name) is None:
                    out.append(name)
        if p.kind == "next_link" and not p.next_selector:
            out.append("next_selector")
        if p.kind == "load_more" and not p.load_more_selector:
            out.append("load_more_selector")
        if p.kind in ("page_param", "offset_param") and not p.param:
            out.append("pagination_param")
        return out

    def compact(self) -> str:
        """JSON for prompts (without the raw sample)."""
        return json.dumps(self.model_dump(exclude={"sample"}, exclude_defaults=True), indent=1)


TOOL_NAME = "record_findings"
MAX_SELECTOR_CHARS = 150
MAX_KEY_CHARS = 60
# Findings the pagination check depends on: changing one invalidates an earlier check.
VERIFY_INPUTS = frozenset(
    {
        "strategy", "listing_url", "card_selector", "title_selector", "frame_url_contains",
        "api_endpoint", "api_method", "api_items_path", "api_post_body_json", "api_title_key",
    }
)  # fmt: skip


@dataclass(frozen=True)
class _Argument:
    kind: Any  # the type its value must have
    section: str  # the part of `Findings` it belongs to; "" for `Findings` itself
    attr: str
    entry: str | None = None  # the field of the record, when `attr` is a dict by field
    check: Literal["", "selector", "key"] = ""


def _arguments(task: ScrapeTask) -> dict[str, _Argument]:
    """The flat arguments of `record_findings`, by name."""
    text, number, flag, texts = str, int, bool, list[str]

    def key(section: str, attr: str, entry: str | None = None) -> _Argument:
        return _Argument(text, section, attr, entry, "key")

    def selector(section: str, attr: str, entry: str | None = None) -> _Argument:
        return _Argument(text, section, attr, entry, "selector")

    names = [f.name for f in task.fields]
    return {
        "strategy": _Argument(Strategy, "", "strategy"),
        "listing_url": _Argument(text, "", "listing_url"),
        "allowed_domains": _Argument(texts, "", "allowed_domains"),
        "displayed_count": _Argument(number, "", "displayed_count"),
        "api_endpoint": _Argument(text, "api", "endpoint"),
        "api_method": _Argument(Literal["GET", "POST"], "api", "method"),
        "api_items_path": key("api", "items_path"),
        "api_post_body_json": _Argument(text, "api", "post_body"),
        "api_title_key": key("api", "title_key"),
        "api_url_key": key("api", "url_key"),
        "api_url_template": _Argument(text, "api", "url_template"),
        **{f"api_{n}_key": key("api", "field_keys", n) for n in names},
        "card_selector": selector("html", "card_selector"),
        "title_selector": selector("html", "title_selector"),
        "url_selector": selector("html", "url_selector"),
        **{f"{n}_selector": selector("html", "field_selectors", n) for n in names},
        "frame_url_contains": _Argument(text, "html", "frame_url_contains"),
        "pagination_kind": _Argument(PaginationKind, "pagination", "kind"),
        "pagination_param": key("pagination", "param"),
        "pagination_start": _Argument(number, "pagination", "start"),
        "page_size": _Argument(number, "pagination", "page_size"),
        "pagination_in_body": _Argument(flag, "pagination", "in_body"),
        "next_selector": selector("pagination", "next_selector"),
        "load_more_selector": selector("pagination", "load_more_selector"),
        "detail_adds_fields": _Argument(texts, "detail", "adds_fields"),
        **{f"detail_{n}_selector": selector("detail", "field_selectors", n) for n in names},
        "browser_actions": _Argument(texts, "", "browser_actions"),
        "notes": _Argument(text, "", "notes"),
        "early_stop": _Argument(EarlyStop, "", "early_stop"),
    }


def findings_tool(task: ScrapeTask) -> ToolSpec:
    """The `record_findings` tool for `task`; every argument is optional."""
    fields: dict[str, Any] = {
        name: (argument.kind | None, None) for name, argument in _arguments(task).items()
    }
    return ToolSpec(
        name=TOOL_NAME,
        description=f"Record what you have learned about how the site lists its {task.plural}. "
        "Give only the arguments you know; call again to add or correct.",
        parameters=create_model(TOOL_NAME, **fields).model_json_schema(),
    )


@dataclass
class Merge:
    changed: list[str] = field(default_factory=list)  # arguments that changed a finding
    ignored: list[str] = field(default_factory=list)  # unknown or unusable arguments


def _usable(value: str, check: str) -> bool:
    """Whether `value` can be a selector or a key, and not (say) a model's leaked reasoning."""
    if not check:
        return True
    if len(value) > (MAX_SELECTOR_CHARS if check == "selector" else MAX_KEY_CHARS):
        return False
    if "\n" in value:
        return False
    if check == "selector" and value != ".":
        try:
            BeautifulSoup("", "html.parser").select_one(value)
        except Exception:  # soupsieve raises several types
            return False
    return True


def merge_findings(f: Findings, args: dict[str, Any], task: ScrapeTask) -> Merge:
    """Merge the non-null arguments of a `record_findings` call into `f`."""
    known = _arguments(task)
    out = Merge()
    paged = False
    for name, raw in args.items():
        if raw is None:
            continue
        argument = known.get(name)
        if argument is None:
            out.ignored.append(name)
            continue
        try:
            value = TypeAdapter(argument.kind).validate_python(raw)
            if name == "api_post_body_json":
                value = json.loads(value)
                if not isinstance(value, dict):
                    raise ValueError("not an object")
        except (ValidationError, ValueError):
            out.ignored.append(name)
            continue
        if isinstance(value, str) and not _usable(value, argument.check):
            out.ignored.append(name)
            continue
        target = getattr(f, argument.section) if argument.section else f
        if argument.entry is None:
            if getattr(target, argument.attr) == value:
                continue
            setattr(target, argument.attr, value)
        else:
            by_field = getattr(target, argument.attr)
            if by_field.get(argument.entry) == value:
                continue
            by_field[argument.entry] = value
        out.changed.append(name)
        paged |= argument.section == "pagination"
    # a site that shows records after all was not one to stop at
    if {"card_selector", "api_endpoint"} & set(out.changed) and "early_stop" not in out.changed:
        f.early_stop = None
    if paged or VERIFY_INPUTS.intersection(out.changed):
        f.pagination.verified = False
    return out
