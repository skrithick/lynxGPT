"""What the ingestion tests stand on: a fake institute site, bucket, Firecrawl and model, and the
earlier backend's change hash, written out as it was."""

from __future__ import annotations

import hashlib
import io
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import pytest
from botocore.exceptions import ClientError
from bs4 import BeautifulSoup
from markdownify import markdownify
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select

from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.documents import Converter
from lynxlib.fetch import Fetcher
from lynxlib.llm import LLMSettings
from lynxlib.llm.fake import FakeLLM
from lynxlib.llm.types import EmbedTask, Usage
from lynxlib.retrieval.models import Chunk
from lynxlib.storage import FileStore
from nitt.app import Nitt
from nitt.models import Notice, NoticeVersion, SitePage
from nitt.rules import NOTICES_URL, SITE_DOMAINS
from nitt.settings import NittSettings

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)
NAIVE_NOW = NOW.replace(tzinfo=None)
HOST = "https://www.nitt.edu"
HTML = "text/html; charset=utf-8"
PDF = "application/pdf"


def page(body: str, title: str = "A page") -> str:
    return (
        f"<html><head><title>{title}</title></head><body><div class='menu'>Menu</div>"
        f"<div class='inner-content'>{body}</div></body></html>"
    )


def paragraph(topic: str) -> str:
    """Text long enough that a page is not taken for one built by JavaScript."""
    return f"<p>{f'This is about {topic}. ' * 12}</p>"


def make_pdf(*lines: str) -> bytes:
    """A PDF with one line of text per page; an empty line makes a page with no text layer."""
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    for line in lines:
        sheet = writer.add_blank_page(width=3000, height=200)
        sheet[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 10 100 Td ({line}) Tj ET".encode())
        sheet.replace_contents(content)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def text_pdf(topic: str) -> bytes:
    return make_pdf(f"This PDF has a text layer about {topic}. " * 4)


def mixed_pdf(topic: str) -> bytes:
    """A page of text, then one whose words are drawn as lines."""
    writer = PdfWriter(clone_from=io.BytesIO(make_pdf(f"This is about {topic}. " * 20, "")))
    drawing = DecodedStreamObject()
    drawing.set_data(b"10 10 m 20 20 l S\n" * 2000)
    writer.pages[1].replace_contents(drawing)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def scan_pdf(name: str) -> bytes:
    """Too little text for its page, as a scan has; the name makes the file's bytes differ."""
    return make_pdf(name)


# --- the earlier backend's change hash ----------------------------------------------------


def geese_hash(*parts: str) -> str:
    """`content_hash(canonicalize("".join(parts)))` of the earlier backend."""
    canonical = re.sub(r"\s+", " ", "".join(parts)).strip().lower()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def geese_html(html: str, url: str) -> str:
    """What the earlier `read_html` hashed for a page, thin or not: its main content as Markdown."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    main = soup.select_one("div.inner-content") or soup.body or soup
    for a in main.find_all("a", href=True):
        a["href"] = urljoin(url, str(a["href"]).strip())
    return str(markdownify(str(main), heading_style="ATX", strip=["img"])).strip()


def geese_pdf(data: bytes) -> str:
    """The earlier `read_pdf`: the text layer, or a scan's file digest."""
    reader = PdfReader(io.BytesIO(data))
    text = "\n".join(p.extract_text() or "" for p in reader.pages)
    if len(text.strip()) >= 100 * max(len(reader.pages), 1):
        return text
    return hashlib.sha256(data).hexdigest()


# --- the fakes ----------------------------------------------------------------------------


class Site:
    """`pages` maps a URL to (status, content type, body). Anything else is a 404."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[int, str, bytes]] = {}
        self.redirects: dict[str, str] = {}
        self.asked: list[str] = []

    def put(
        self, path: str, body: str | bytes, content_type: str | None = None, status: int = 200
    ) -> str:
        url = path if path.startswith("http") else f"{HOST}{path}"
        data = body.encode() if isinstance(body, str) else body
        kind = content_type
        if kind is None:
            kind = PDF if data.startswith(b"%PDF") else HTML
        self.pages[url] = (status, kind, data)
        return url

    def notices(self, *links: str) -> None:
        items = "".join(f"<li><a href='{link}'>A notice</a></li>" for link in links)
        self.put(NOTICES_URL, page(f"<h2>2026</h2><ul>{items}</ul>"))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.asked.append(url)
        if url in self.redirects:
            return httpx.Response(302, headers={"Location": self.redirects[url]})
        status, kind, body = self.pages.get(url, (404, HTML, b"gone"))
        return httpx.Response(status, headers={"Content-Type": kind}, content=body)


class Bucket:
    """The S3 client that a `FileStore` uses."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.gets: list[str] = []
        self.broken: Callable[[str], bool] = lambda key: False
        self.refusal = "AccessDenied"  # the code a broken key is refused with
        self.on_call: Callable[[], None] = lambda: None

    def head_bucket(self, **kw: Any) -> None:
        pass

    def put_object(self, *, Key: str, Body: bytes, **kw: Any) -> None:
        self.on_call()
        if self.broken(Key):
            raise ClientError({"Error": {"Code": self.refusal, "Message": ""}}, "PutObject")
        self.puts.append(Key)
        self.objects[Key] = Body

    def get_object(self, *, Key: str, **kw: Any) -> dict[str, Any]:
        self.on_call()
        self.gets.append(Key)
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": ""}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


class Model(FakeLLM):
    """`fail` is raised for a text that holds `fail_on`."""

    def __init__(self) -> None:
        super().__init__(settings=LLMSettings(_env_file=None, llm_embed_concurrency=1))
        self.fail: BaseException | None = None
        self.fail_on = ""
        self.on_call: Callable[[], None] = lambda: None

    async def _embed_batch(
        self, texts: list[str], task: EmbedTask
    ) -> tuple[list[list[float]], Usage]:
        self.on_call()
        if self.fail and any(self.fail_on in text for text in texts):
            raise self.fail
        return await super()._embed_batch(texts, task)

    @property
    def embedded(self) -> list[str]:
        return [m.content for call in self.calls for m in call.messages]


class World:
    def __init__(self, db: Database, tmp_path: Path) -> None:
        self.db = db
        self.site = Site()
        self.bucket = Bucket()
        self.llm = Model()
        self.clock = FixedClock(NOW)
        self.key = "fc-key"
        self.ocr: list[dict[str, Any]] = []  # what Firecrawl was asked
        self.uploads: list[bytes] = []  # the files it was sent
        self.ocr_status: dict[str, int] = {}  # URLs that Firecrawl answers with an error
        self.max_pages = 0  # FIRECRAWL_MAX_PAGES
        self.sitemap = tmp_path / "sitemap.json"
        self.threshold = "low"
        self.at_once = 1  # the tests' one connection cannot serve two items at the same time

    @property
    def converted(self) -> list[str]:
        return [body["url"] for body in self.ocr]

    def _firecrawl(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/parse":  # single pages of a file, uploaded
            self.uploads.append(request.content)
            pages = [{"pageNumber": 1, "markdown": "Text of the unread page"}]
            return httpx.Response(200, json={"data": {"markdown": "x", "pages": pages}})
        body = json.loads(request.content)
        self.ocr.append(body)
        if body["url"] in self.ocr_status:
            return httpx.Response(self.ocr_status[body["url"]])
        cap = body.get("parsers", [{}])[0].get("maxPages")
        read = f"Text of the first {cap} pages" if cap else "Converted text"
        markdown = f"{read} of {body['url']}. " * 5
        return httpx.Response(200, json={"data": {"markdown": markdown}})

    def nitt(self) -> Nitt:
        settings = Settings(
            database_url="postgresql+asyncpg://nobody:x@127.0.0.1:1/none",
            firecrawl_api_key=self.key,
            firecrawl_requests_per_minute=0,
            firecrawl_max_pages=self.max_pages,
            fetch_retries=0,
            crawl_threshold=self.threshold,
            storage_bucket="files",
        )
        deps = Deps(settings, self.db, Cache.disabled(), self.llm, self.clock)
        return Nitt(
            deps,
            NittSettings(nitt_sitemap_path=self.sitemap, nitt_ingest_at_once=self.at_once),
            store=FileStore(settings, client=self.bucket),
            fetcher=lambda: Fetcher(
                settings,
                allowed_domains=SITE_DOMAINS,
                delay_s=0,
                per_host=6,
                transport=httpx.MockTransport(self.site),
            ),
            converter=lambda: Converter(settings, transport=httpx.MockTransport(self._firecrawl)),
        )

    def lose_database(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """From now on no session opens, until `monkeypatch.undo()`."""

        def gone() -> Any:
            raise OSError("driver detail")

        monkeypatch.setattr(self.db, "session", gone)
        monkeypatch.setattr(self.db, "read", gone)

    def map(self, *entries: str | dict[str, Any]) -> None:
        """Write the crawl's sitemap: a URL, or an entry's fields."""
        rows = []
        for entry in entries:
            fields = {"url": entry} if isinstance(entry, str) else entry
            kind = "pdf" if fields["url"].endswith(".pdf") else "html"
            rows.append({"content_type": kind, "relevance": "high", **fields})
        self.sitemap.write_text(json.dumps(rows), encoding="utf-8")

    async def rows[T: (Notice, NoticeVersion, SitePage, Chunk)](self, model: type[T]) -> list[T]:
        async with self.db.read() as s:
            return list(await s.scalars(select(model).order_by(model.id)))
