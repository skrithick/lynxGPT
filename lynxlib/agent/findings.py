"""What was learned about a site."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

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
