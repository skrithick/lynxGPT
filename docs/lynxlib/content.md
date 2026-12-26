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

`AsyncFetcher` is the client for **many hosts at once**: `parallel` requests in flight over all of
them, each host at a pace of its own, over HTTP/1.1. It connects to public addresses only, checked on
every connection, so also after a redirect; there is no `allowed_domains`.

```python
from lynxlib.fetch import AsyncFetcher, FetchSettings, SharedPace


def servers(host: str) -> str | None:
    """Shops on the same servers, which count their requests together."""
    return host.partition(".")[2] if host.endswith(".shops.example") else None


async def read(settings: FetchSettings) -> list[dict[str, object]]:
    http = AsyncFetcher(
        settings,
        delay_s=0.25,  # to begin with; FETCH_DELAY_S if left out
        fastest_s=0.04,  # adapts: faster while a host answers quickly, slower for good at a 429
        intervals={"api.example.org": 1.0},  # fixed, for this host and its subdomains
        shared=SharedPace(
            servers,
            interval_s=0.5,  # known to be safe: the start, and the slowest it gets
            pause_s=15.0,  # for the whole group after a 429
            fastest_s=0.15,  # adapts, slower for 3 minutes at a 429; left out, it stays at interval_s
            intervals={"old.shops.example": 1.0},  # fixed, for the groups named here
        ),
        parallel=200,
        cookies_per_host=True,  # one store for hundreds of hosts makes every request slow
    )
    try:
        return await http.get_json("https://api.example.org/items", {"page": 1})
    finally:
        await http.aclose()
```

- `get_json`, `post_json` and `get_text` cover most uses. `request` gives the `Response` and takes a raw
  body as `content`. The errors are those of `Fetcher`, and a reply that is not JSON is a `FetchError`
  too. `read_json(response)` reads JSON from the bytes; prefer it to `response.json()`, which believes
  a wrong charset.
- `private_hosts` names hosts that may have a private address. A `transport` passed in, as tests do,
  replaces the address check.
- Without `fastest_s` the delay is fixed. Redirect hops are not paced. Cookies are kept for the client's
  life.
- Helpers for a site's own API: `expect(data, key, kind)` checks a reply's shape, `build(items, make)`
  leaves out malformed items, `read_pages(get, size, cap)` reads offset pages at once.
  `sitemap_urls(body, max_bytes=...)` reads a sitemap, gzipped or not.

`fetch.addresses` tells public addresses from private ones and looks names up. Of the URL helpers,
`is_allowed_host`, `absolute_url`, `host_of`, `split_url` and `registrable_domain` ("acme.co.in") never
raise. `canonical_url` gives one spelling of a URL, without tracking parameters, and raises
`ValueError` on a malformed one.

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
- It connects over IPv6 or IPv4, whichever answers. A crawl far slower than a browser is worth
  measuring over each (`curl -4`, `curl -6`): some networks carry one of them many times slower.
- A default port in a link (`https://example.org:443/`) is left out, so one page is crawled once.
  For a site that answers under two names, `host_aliases=(("example.org", "www.example.org"),)` does
  the same.
- `drop_reason(rules, url, link_text)` says which rule drops a URL: use it to debug rules.

## `lynxlib.documents`

`read_html` and `read_pdf` work locally and cost nothing. Each gives a `Document`: `title`, `text`
(Markdown for HTML), `fingerprint` and `convert`, which is "ocr" for a scan, "render" for a page built
by JavaScript, else None. `Converter` sends just those two kinds to Firecrawl, which costs credits.

`read_html(..., leave_out="a.edit")` leaves out what a CSS selector names, inside the content too.

A PDF counts as a scan by its average, so a few pages without text in a long file go unnoticed. With
`read_pdf(..., find_unread=True)` they are found: `convert` is then "ocr_pages", and `Converter`
uploads only those pages (a credit each) and puts their text in its place among the others. Blank
pages are told apart by what they draw and are not sent; covers and photographs are.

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
  `parse_salary(text, indian=True)` also reads lakh, LPA, crore and "Rs 25000 pm", and refuses
  amounts nobody would be paid. Without it, "12 LPA" is read as 12 an hour.
- Places: `cities(text)` gives the Indian cities a location names, each by one name ("Gurgaon /
  Bombay" is Gurugram, Mumbai), and `canonical_city(name)` that of a single one;
  `documents.places.CITY_NAMES` maps every spelling. Cities of other countries are not known.
  `place_text(value)` puts a place from JSON (a text, an object, a list of them) into words, and
  `address_text(item)` does it from an object's own city, state and country keys only.
- `to_blocks(source, scrub=None, max_chars=None)` turns a fragment of HTML, or plain text, into one
  block a line, with "## " before a heading and "- " before a list item. It is about nine times as
  fast as `read_html`, but keeps no links or tables and picks no main content: use it for a record's
  text, and `read_html` for a page. `scrub` is applied to each line.
- `strip_contacts(text, keep=None)` removes email addresses and phone numbers (Indian and US forms).
- Plain forms: `squash` (one line, single spaces), `fold` (lower case, no accents, for looking up
  names), `slugify`, and `soften_capitals(text, keep=())`, which writes a title that is ALL IN
  CAPITALS as Words. It keeps words of up to three letters, and those in `keep` as given there.
- `documents.feed.feed_items(body)` reads an RSS feed: a dict of texts for each item. It refuses a
  feed that was cut short. A large one takes a second: call it with `asyncio.to_thread`.
- Parts of a page: `dom.parse_dom` gives an lxml tree, `visible_text` and `visible_strings` what a
  reader sees of it, and `main_html` the page's own content as HTML, without menus, forms and lists of
  links. It takes the tree apart, so call it last. `embedded.embedded_json` gives the JSON in a page's
  scripts and attributes, `schema_nodes(doc, "Event")` its schema.org data, and `walk`, `pick` and
  `leaves` find things in JSON of any shape. Import them from `documents.dom` and `documents.embedded`.
- Two hashes: `content_hash` ignores case and spacing, `digest` is of the exact text and shorter.
  Neither, nor `to_blocks`, may change its result: apps store ids and hashes made with them.
- `documents.text.storable` removes what Postgres refuses (NUL, lone surrogates). Use it on any
  outside text you store. `to_blocks` already does.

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
- The vector index is approximate. From some ten thousand chunks on, above all with many that are
  nearly alike (long lists), it can miss the nearest one. Pass `Corpus(search_width=400)` (1 to
  1000, server's default 40) to have it look further, and measure against a search without it.
- One document at several addresses would fill an answer with copies. Give `Source` a `same`
  expression (such as a hash of the content; NULL: a copy of nothing): items of equal value, of any
  source, then give each passage once, credited to the copy that comes first. All stay stored.
  Copies are taken to have equal text: passages are matched by their position.
- Similarity search cannot answer "what is the latest?". Pass `extra_hits`, built on
  `corpus.leading(source, order_by=..., limit=...)`. It is given the question as asked. To decide
  by what a follow-up means instead ("any more of those?"), pass `extra_hits_take_query=True`: it
  is then given the query that is searched for (the rewritten follow-up; the question itself where
  nothing was rewritten or the rewrite failed).
- Items that repeat each period crowd the current one out of a search. `extra_hits` can search the
  recent ones alone: `corpus.search(query, among=("articles", Article.published_at >= since))`. It
  takes any condition on the source's table and compares each of those chunks without the index, so
  keep it to some thousand. Give it a `max_distance` of its own, or it always finds something.
- `extra_hits` runs before the search. `Answerer(extra_hits_at_once=True)` runs both side by side,
  which is quicker; several searches inside `extra_hits` can share `corpus.db.at_once(...)`. The
  question is still embedded once. The timing log then has `find_ms` for the two together.
- A model sometimes replies with nothing, which is an `LLMCallError`. `Answerer(retry_empty=True)`
  asks once more first.
- Two answerers of one corpus that differ only in `extra_hits` or `extra_hits_take_query` need
  different prompts or names, or they share cached answers.
- A follow-up costs one extra small call, to rewrite it. The caller passes the history; the server
  keeps none.
- For longer conversations: `Answerer(history_turns=, history_answer_chars=)` reads more than the last
  3 turns and 300 characters of an answer. What lies before them is given as
  `ask(question, history, summary=...)`, which `await answerer.summarize(old_turns, summary=before)`
  makes with one model call, by the wording in `AnswerPrompt.summary`. The caller keeps the text and
  decides when to make it: best every few turns, while nobody waits, with the last turns left out, as
  a follow-up is mostly about those. If it fails, go on with the turns.
- `Answerer(personal=True)` also rewrites a question about the one who asks ("when are my exams?") if
  something was said before, and every question once they spoke of themselves or there is a summary, so
  that the search knows which programme or office is meant. Let `AnswerPrompt.rewrite` say to name it.
- `stream(question, history)` is `ask` in pieces: it yields the model's text as it is written (`str`),
  then the `Answer`. The pieces are a preview, with the passage numbers the model was given; the
  `Answer` renumbers them, so show it in their place. A cached answer, or "nothing found", comes
  without pieces. Close the generator if you stop early (`contextlib.aclosing`). To send it to a
  browser, see `web.events` in [foundations](foundations.md).
- `ask` and `stream` log one `retrieval.timing` line per question, without its text: `outcome` (`answered`,
  `cached`, `nothing_found`, `failed`), `total_ms`, and the milliseconds of each step that ran:
  `cache_ms`, `rewrite_ms`, `extra_ms`, `embed_ms`, `search_ms` (the database), `model_ms`, and
  for a stream `first_ms`: the part of `model_ms` before the first piece.
- Run one writing command per corpus at a time: wrap it in `db.exclusive` (see
  [foundations](foundations.md)).
- `await corpus.reindex()` rebuilds the vector index, for after many chunks were replaced or
  removed. All corpora share the index: searches and writes of every one wait while it runs.

## Known limits

- Campus-only or otherwise private addresses are refused where addresses are checked (scripts, agent);
  the plain `Fetcher` only checks host names. `AsyncFetcher` refuses them unless `private_hosts` names
  the host.
- Searching needs pgvector 0.8 or newer; migration 0002 checks.
