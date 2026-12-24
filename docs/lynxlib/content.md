# Content: fetch, crawl, documents, storage, retrieval

The usual path of an institute page: `crawl` finds it → `fetch` gets it → `documents` turns it into
text → `retrieval` stores and answers from it. Each block works without the others.

## `lynxlib.fetch`

`Fetcher` is a polite **synchronous** client, safe to share between threads: delay and limit per host,
retries, redirect checks. From async code run it through `prefetch`, which works a few items ahead and
yields in order.

```python
from lynxlib.fetch import FetchError, Fetcher, FetchSettings, prefetch


async def fetch_all(urls: list[str], settings: FetchSettings) -> None:
    fetcher = Fetcher(settings, allowed_domains=["example.org"])
    try:
        async for url, page in prefetch(urls, fetcher.get, workers=4):
            try:
                print(url, page.result().status)
            except FetchError as exc:  # HttpError, BlockedError (401, 403, 429), UnreachableError
                print(url, exc)
    finally:
        fetcher.close()
```

Pass `allowed_domains` whenever a URL comes from a page or a user. A URL outside them, asked for or
redirected to, raises `DisallowedError` (a `FetchError`), so it can be told from a failed request.
`fetch.addresses` tells public addresses from private ones. `is_allowed_host`, `absolute_url` and
`host_of` never raise.

## `lynxlib.crawl`

`crawl_site` runs Scrapy in a child process, breadth first, obeys robots.txt and adds the pages it did
not know to a JSON sitemap file. The site's rules are data that the app supplies.

```python
from pathlib import Path

from lynxlib.crawl import CrawlResult, CrawlRules, crawl_site
from lynxlib.deps import Settings

RULES = CrawlRules(
    start_urls=("https://example.org/",),
    allowed_domains=("example.org",),
    blocked_paths=(r"/login", r"/gallery/"),  # regular expressions, any case
    pdf_min_year=2023,
)


async def crawl(settings: Settings) -> CrawlResult:
    return await crawl_site(RULES, settings, Path("data/sitemap.json"), max_new_pages=50)
```

- It finds pages; it does not keep their text. Fetch them afterwards from the sitemap.
- `relevance` of an entry is "high" or "low"; "skip" is neither stored nor followed. With
  `CRAWL_THRESHOLD=high`, a model labels the new pages that the rules leave undecided, using
  `classify_prompt` (which may use `{url}`, `{title}`, `{content_preview}`). That costs one call per
  such page; the default "low" costs nothing.
- With `pdf_allow`, only PDFs whose path matches it are fetched. `pdf_allow_link_text` also lets in
  one whose link says what it is ("Syllabus" for `doc_123.pdf`). Any link to it counts, also a later
  one. The other rules still apply.
- `drop_reason(rules, url, link_text)` says which rule drops a URL: use it to debug rules.

## `lynxlib.documents`

`read_html` and `read_pdf` work locally and cost nothing. Each gives a `Document`: `title`, `text`
(Markdown for HTML), `fingerprint` and `convert`, which is "ocr" for a scan, "render" for a page built
by JavaScript, else None. `Converter` sends just those two kinds to Firecrawl, which costs credits.

```python
from lynxlib.documents import Converter, Document, DocumentSettings, read_pdf


async def text_of(
    data: bytes, url: str, known: str | None, settings: DocumentSettings
) -> str | None:
    doc: Document = read_pdf(data, url, min_chars_per_page=settings.pdf_min_chars_per_page)
    if doc.fingerprint == known:
        return None  # unchanged: no credits, no embedding
    converter = Converter(settings)  # one per run
    try:
        reading = await converter.read(doc)
    finally:
        await converter.aclose()
    # If not reading.complete: use the text, but do not store the fingerprint, so the next run
    # tries again. Without a key every scan ends up here.
    return reading.text
```

- OCR covers every page of a PDF by default (`FIRECRAWL_MAX_PAGES=0`). Keep it so: a cut-off scan
  loses content silently.
- `DocumentError` means a damaged or password-protected file.
- `Reading.unreadable` is True when Firecrawl was asked and could not read this very document (a
  scan too long for it, or a refusal that is not about the key, the credits or the rate limit).
  Asking again is likely to fail the same way: count such answers and stop asking. Outages, wrong
  keys and missing credits leave it False.
- Parsers of scraped values, which never raise: `clean_text`, `clean_list`, `parse_salary`,
  `parse_posted` (relative dates too), `detect_remote`, `parse_country`, `find_date`.
- `documents.text.storable` removes what Postgres refuses (NUL, lone surrogates). Use it on any
  outside text you store.

## `lynxlib.storage`

`FileStore(settings)` is one bucket of any S3-compatible service: `put`, `get`, `list_keys`,
`delete`, `ensure_bucket`. All async.

- `get(key)` returns the whole object as bytes, in memory, or None if there is no such object. Any
  other failure raises `StorageError`.
- `put` raises `ObjectTooLargeError`, a `StorageError`, when the provider refuses that one object
  for its size, so a run over many files can leave it out and go on.

## `lynxlib.retrieval`

The app keeps its items in its own tables, with an integer id, a title and a URL. A `Corpus` keeps
their chunks. An `Answerer` answers from them with numbered citations.

```python
from lynxlib.deps import Deps
from lynxlib.retrieval import Answer, Answerer, AnswerPrompt, Corpus, Source, Turn
from lynxlib.registry.models import Site  # stands in for the app's own table

PROMPT = AnswerPrompt(
    system="Answer only from the numbered passages and cite them as [1].",
    rewrite="Rewrite the last question so that it can be searched for on its own.",
    no_answer="I could not find that.",
)


def corpus_of(deps: Deps) -> Corpus:
    sources = {"page": Source(id=Site.id, title=Site.name, url=Site.url)}
    return Corpus(deps.db, deps.llm, name="myapp", sources=sources, settings=deps.settings)


async def store(deps: Deps, item_id: int, title: str, markdown: str) -> None:
    corpus = corpus_of(deps)
    # Outside any transaction. `reuse` keeps the vectors of the chunks that did not change.
    chunks = await corpus.embed(title, markdown, reuse=("page", item_id))
    async with deps.db.session() as s, s.begin():
        # ... write the item's own row here, in the same transaction ...
        await corpus.replace(s, "page", item_id, chunks)


async def ask(deps: Deps, question: str) -> Answer:
    answerer = Answerer(
        corpus_of(deps),
        deps.llm,
        deps.cache,
        deps.clock,
        prompt=PROMPT,
        settings=deps.settings,
    )
    return await answerer.ask(question, history=[Turn("Who runs it?", "The dean.")])
```

- Chunks have no foreign key to the item. Deleting an item must also call
  `corpus.replace(s, source, item_id, [])`.
- Every write raises the corpus's version, and cached answers are keyed by it: no manual
  invalidation.
- One document at several addresses would fill an answer with copies. Give `Source` a `same`
  expression (such as a hash of the content; NULL: a copy of nothing): items of equal value, of any
  source, then give each passage once, credited to the copy that comes first. All stay stored.
  Copies are taken to have equal text: passages are matched by their position.
- Similarity search cannot answer "what is the latest?". Pass `extra_hits`, built on
  `corpus.leading(source, order_by=..., limit=...)`. It is given the question as asked. To decide
  by what a follow-up means instead ("any more of those?"), pass `extra_hits_take_query=True`: it
  is then given the query that is searched for (the rewritten follow-up; the question itself where
  nothing was rewritten or the rewrite failed).
- Two answerers of one corpus that differ only in `extra_hits` or `extra_hits_take_query` need
  different prompts or names, or they share cached answers.
- A follow-up costs one extra small call, to rewrite it. The caller passes the history; the server
  keeps none.
- `ask` logs one `retrieval.timing` line per question, without its text: `outcome` (`answered`,
  `cached`, `nothing_found`, `failed`), `total_ms`, and the milliseconds of each step that ran:
  `cache_ms`, `rewrite_ms`, `extra_ms`, `embed_ms`, `search_ms` (the database), `model_ms`.
- Run one writing command per corpus at a time: wrap it in `db.exclusive` (see
  [foundations](foundations.md)).
- `await corpus.reindex()` rebuilds the vector index, for after many chunks were replaced or
  removed. All corpora share the index: searches and writes of every one wait while it runs.

## Known limits

- Campus-only or otherwise private addresses are refused where addresses are checked (scripts, agent);
  the plain `Fetcher` only checks host names.
- Searching needs pgvector 0.8 or newer; migration 0002 checks.
