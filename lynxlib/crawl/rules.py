"""One site's crawl rules as plain data: which URLs to fetch and how to label what comes back.

Nothing here fetches or calls a model, and no URL or page text makes these functions raise.
"""

from __future__ import annotations

import re
from functools import lru_cache
from string import Formatter
from typing import Literal
from urllib.parse import SplitResult, unquote, urlsplit

from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, Field, field_validator

from lynxlib.documents.text import storable, title_from_url
from lynxlib.fetch.urls import is_allowed_host

Relevance = Literal["high", "low", "skip"]

_PREVIEW_CHARS = 1500
NOT_ALLOWED_PDF = "PDF not on the allowlist"
_PLACEHOLDERS = frozenset({"url", "title", "content_preview"})
_DEFAULT_PORT = re.compile(
    r"^(http://[^/?#]*):80(?=[/?#]|$)|^(https://[^/?#]*):443(?=[/?#]|$)", re.IGNORECASE
)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")


@lru_cache(maxsize=256)  # outside the model, so equality and copies never see compiled forms
def _compiled(patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, re.IGNORECASE) for p in patterns)


def _matches(patterns: tuple[str, ...], text: str) -> bool:
    return any(p.search(text) for p in _compiled(patterns))


class CrawlRules(BaseModel):
    """Patterns are regular expressions matched without case; `dead_page_text` is plain text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_urls: tuple[str, ...] = Field(min_length=1)
    allowed_domains: tuple[str, ...] = Field(min_length=1)  # their subdomains too
    https_only: bool = False
    # (host, the host to use in its place), for a site that answers under two names
    host_aliases: tuple[tuple[str, str], ...] = ()
    dead_paths: tuple[str, ...] = ()  # exact paths, with or without the last "/"
    allowed_extensions: tuple[str, ...] = ("", ".html", ".htm", ".php", ".pdf", ".asp", ".aspx")
    blocked_paths: tuple[str, ...] = ()  # unquoted path, query as written; lowercase
    pdf_allow: tuple[str, ...] = ()  # if given, a PDF's path must match one
    pdf_allow_link_text: tuple[str, ...] = ()  # or the text of a link to it one of these
    pdf_min_year: int | None = None  # drop a PDF whose file name holds an earlier year
    pdf_year_exempt: tuple[str, ...] = ()  # paths the year limit leaves alone
    blocked_link_text: tuple[str, ...] = ()
    dead_page_text: tuple[str, ...] = (  # error pages served with status 200
        "The requested page does not exist.",
        "The requested URL was not found on this server.",
        "404 Not Found",
        "Page Not Found",
        "No page found",
        "Oops! This page does not seem to exist",
    )
    pdf_skip_names: tuple[str, ...] = ()
    pdf_keep_names: tuple[str, ...] = ()
    min_text_chars: int = Field(80, ge=0)
    classify_prompt: str | None = None  # may use {url}, {title} and {content_preview}

    @field_validator(
        "start_urls",
        "allowed_domains",
        "dead_paths",
        "blocked_paths",
        "pdf_allow",
        "pdf_allow_link_text",
        "pdf_year_exempt",
        "blocked_link_text",
        "dead_page_text",
        "pdf_skip_names",
        "pdf_keep_names",
    )
    @classmethod
    def _no_blank_entry(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not all(entry.strip() for entry in v):
            raise ValueError("a blank entry would match everything or nothing")
        return v

    @field_validator("allowed_extensions")
    @classmethod
    def _dotted(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not all(e == "" or e.startswith(".") for e in v):
            raise ValueError('each is "" or starts with "."')
        return v

    @field_validator(
        "blocked_paths",
        "pdf_allow",
        "pdf_allow_link_text",
        "pdf_year_exempt",
        "blocked_link_text",
        "pdf_skip_names",
        "pdf_keep_names",
    )
    @classmethod
    def _patterns_compile(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        try:
            _compiled(v)
        except (re.error, OverflowError, RecursionError) as exc:
            raise ValueError(f"invalid pattern: {exc}") from exc
        return v

    @field_validator("classify_prompt")
    @classmethod
    def _known_placeholders(cls, v: str | None) -> str | None:
        for _, name, spec, conversion in Formatter().parse(v or ""):
            if name is not None and (name not in _PLACEHOLDERS or spec or conversion):
                raise ValueError("use only {url}, {title} and {content_preview}; double a brace")
        return v


def _split(url: str) -> SplitResult | None:
    try:
        parts = urlsplit(url)
        _ = parts.port  # only reading it shows a port that is not a number
    except ValueError:
        return None
    return parts


def is_pdf(url: str, content_type: str) -> bool:
    """By the content type, or a path ending in ".pdf"."""
    parts = _split(url)
    path = parts.path.lower() if parts else ""
    return "application/pdf" in content_type.lower() or path.endswith(".pdf")


def normalize(rules: CrawlRules, url: str) -> str:
    """The form of a link to check and fetch, so that one page is not crawled twice."""
    # A port that goes without saying, as in "https://example.org:443/", names no other page.
    url = _DEFAULT_PORT.sub(r"\1\2", url, count=1)
    if rules.https_only and url[:7].lower() == "http://":
        url = f"https://{url[7:]}"
    for alias, host in rules.host_aliases:
        start = re.match(rf"(https?://){re.escape(alias)}(?=[/?#]|$)", url, re.IGNORECASE)
        if start:
            return f"{start[1]}{host}{url[start.end() :]}"
    return url


def drop_reason(rules: CrawlRules, url: str, link_text: str = "") -> str | None:
    """Which rule says not to fetch the URL, or None to fetch it."""
    parts = _split(url)
    if parts is None:
        return "unreadable URL"
    if parts.scheme not in ("http", "https"):
        return "not a web address"
    if not is_allowed_host(url, rules.allowed_domains):
        return "domain not allowed"
    bare = parts.path.rstrip("/").lower()
    if any(bare == dead.rstrip("/").lower() for dead in rules.dead_paths):
        return "dead path"
    path = unquote(parts.path).lower()  # so a year in "report%202025" is seen as one
    name = path.rsplit("/", 1)[-1]
    extension = f".{name.rsplit('.', 1)[-1]}" if "." in name else ""
    if extension not in (e.lower() for e in rules.allowed_extensions):
        return "extension not allowed"
    query = f"?{parts.query.lower()}" if parts.query else ""  # quoted: "%2F" is data
    if _matches(rules.blocked_paths, path + query):
        return "blocked path"
    if extension == ".pdf":
        named = _matches(rules.pdf_allow, path) or _matches(rules.pdf_allow_link_text, link_text)
        if rules.pdf_allow and not named:
            return NOT_ALLOWED_PDF
        oldest = rules.pdf_min_year
        if (
            oldest is not None
            and any(int(year) < oldest for year in _YEAR.findall(name))
            and not _matches(rules.pdf_year_exempt, path)
        ):
            return "PDF too old"
    if link_text and _matches(rules.blocked_link_text, link_text):
        return "blocked link text"
    return None


def _read_page(body_text: str) -> tuple[str, str]:
    """An HTML page's title and text."""
    soup = BeautifulSoup(storable(body_text), "lxml")
    title = soup.title.get_text(strip=True) if soup.title else ""
    return title, soup.get_text(" ", strip=True)


def classify(
    rules: CrawlRules, *, url: str, status: int, content_type: str, body_text: str
) -> tuple[Relevance | None, str]:
    """A fetched page's label and title; the label is None where the rules do not decide.

    `body_text` is the HTML as received. A PDF is judged by its file name alone.
    """
    parts = _split(url)
    if parts is None or status >= 400:
        return "skip", ""
    if is_pdf(url, content_type):
        name = unquote(parts.path.rsplit("/", 1)[-1])
        label: Relevance | None = None
        if _matches(rules.pdf_skip_names, name):
            label = "skip"
        elif _matches(rules.pdf_keep_names, name):
            label = "high"
        return label, storable(title_from_url(url))
    try:
        title, text = _read_page(body_text)
    except Exception:  # a page the parser gives up on is kept
        return "low", ""
    preview = text[:_PREVIEW_CHARS]
    if len(text) < rules.min_text_chars or any(s in preview for s in rules.dead_page_text):
        return "skip", title
    return None, title


def fill_prompt(rules: CrawlRules, *, url: str, content_type: str, body_text: str) -> str | None:
    """What to ask a model about a page `classify` left undecided; None without a template."""
    if rules.classify_prompt is None:
        return None
    parts = _split(url)
    path = parts.path if parts else ""
    if is_pdf(url, content_type):
        title = storable(title_from_url(url))
        name = storable(unquote(path.rsplit("/", 1)[-1]))
        preview = f"[PDF document — binary content, filename: {name}]"
    else:
        try:
            title, text = _read_page(body_text)
        except Exception:  # ask by the URL alone
            title, text = "", ""
        preview = text[:_PREVIEW_CHARS]
    return rules.classify_prompt.format(url=url, title=title, content_preview=preview)


def parse_label(raw: str) -> Relevance:
    """The label in a model's reply. An unclear reply means "low": keeping beats losing."""
    upper = raw.upper()
    return "high" if "HIGH" in upper else "skip" if "SKIP" in upper else "low"
