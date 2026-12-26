# Scraping records: registry, scripts, agent, listing, review

```text
sites.yaml --sync_sites--> Site: pending
                             | Crawler: a model explores the site once and writes a script
                             v
                           Site: active --ScrapeRuntime, every N hours--> records.sync
                             | the result cannot be trusted
                             v
                           Site: needs_review + one open ReviewItem --> a person
```

A model is needed only to write the script. The scheduled runs after that cost no tokens.

## `lynxlib.registry`

```yaml
sites:
  - name: Acme Careers          # the slug, "acme-careers", comes from the name
    url: https://acme.com/careers
    interval_hours: 12          # optional
    key: acme-west              # optional: the slug, instead of the name's
```

`sync_sites(db, load_sites_file(path), default_interval=..., now=...)` adds and updates, never deletes.
Renaming a site makes a new one, unless it has a `key`. A new URL makes it pending again. `Site.status` is `pending`,
`active`, `needs_review` or `disabled`.

The `sites` table is shared by all apps. An app that has its own list, or runs many sites at a time,
uses these instead; each takes the caller's session, so that the app's own tables change with it:

- `service.apply_entries(s, entries, ..., new_status="active")` is `sync_sites` inside a transaction.
  With "active", new and moved sites need no crawl first.
- `service.disable_missing(s, slugs, among=..., now=...)` disables active sites that left the list.
- `batch.claim_sites(s, now=..., lease=..., size=..., among=...)` takes the sites that are due, so that
  no other run takes them. They come back by themselves after `lease` if the run dies.
- `batch.finish_sites(s, [SiteOutcome(...)])` says when they are due again. An empty count keeps the
  old one.

`among` selects the ids of the app's own sites: `select(MySite.site_id)`.

## `lynxlib.scripts`

A script is one synchronous Python file with a `META` dict and `scrape(ctx) -> list[dict]`.
**`lynxlib/scripts/REFERENCE.md` is its full reference** (what may be imported, every `ctx` method,
examples). Read it before writing a script. It is also sent to the model, so keep it exact and short,
and change it whenever `Context` changes.

Scripts are treated as untrusted. The layers, none of which may be loosened for one site's sake:

1. `guard`: static check. Only listed imports and attribute names (`allowed.py`). Before adding a name,
   check every object that has it.
2. `child` + `tree`: a process of its own, an environment without secrets, killed with all it started.
3. `barrier`: an audit hook that refuses files, programs and hosts the script has no business with.
4. `proxy`: browser traffic goes through a proxy in the parent, which refuses other than public
   addresses. An operator can name exceptions in `SDK_PRIVATE_HOSTS`, such as a campus-only site.

`ScriptSettings` reach the child: never put a secret in them.

```python
from lynxlib.deps import Deps
from lynxlib.records.record import RecordType
from lynxlib.scripts.runtime import ScrapeRuntime


async def run_due(deps: Deps, kind: RecordType) -> None:
    runtime = ScrapeRuntime(deps.db, deps.llm, deps.clock, kind, deps.settings, embed=False)
    for out in await runtime.run_many(await runtime.due_slugs(), trigger="schedule"):
        print(out.site_slug, out.status, out.reason)
```

- `RunOutcome.status`: `succeeded`; `voided` (not trusted, nothing written); `skipped`; `discarded`
  (the site or script changed meanwhile); `failed`.
- A run is tried twice, then voided, when the script fails or `judge` finds no valid records
  (`zero_records`), far fewer than last time (`count_drop`) or too many bad ones
  (`too_many_invalid`). So a broken site never empties the table. A voided run sends the site to
  review; one that is only unreachable does so after `SCRAPE_UNREACHABLE_STREAK` runs.
- Without the tables: `executor.run_script(path, site_url=..., allowed_domains=..., mode=...,
  settings=...)`, or `run_source(text, ...)`, gives an `ExecResult`. `known` (the `known_key`s of items
  whose details are stored) saves fetching them again. `complete` is False when pages may have been
  left out: then do not take a missing record for a removed one. `details` and `details_failed` count
  the detail fetches.
- `guard.check_source(text, check_hosts=True)` also refuses an `allowed_domains` such as "com" or an
  address. Use it whenever a model chose the domains.
- Nothing here schedules: call it from cron or a loop. Several processes may, since a site is claimed
  by its `running` row. **All processes need the same timeouts**, from which the age of a dead claim is
  computed.
- `versions`: `list_versions`, `activate_version` (roll back, and make the site active again),
  `void_version`. `add_version` stores a script that something other than the agent wrote, as a
  candidate that `activate_version` can accept; run `guard.check_source` and the script before.
- `ScrapeRun.method` is free for an app that also reads sites without a script. `ScrapeRuntime` leaves
  it empty.

## `lynxlib.agent`

```python
from lynxlib.agent.pipeline import Crawler
from lynxlib.agent.task import Field, ScrapeTask
from lynxlib.deps import Deps
from lynxlib.records.record import RecordType

TASK = ScrapeTask(
    noun="listing",
    plural="listings",
    fields=(Field("company", ("company", "companyname")), Field("skills", ("skills",), many=True)),
    title_keys=("title", "name"),
    url_keys=("url", "applyurl"),
    text_field="description",  # the field for a detail page's full text
    schema_type="JobPosting",  # schema.org
    schema_fields=("description",),
)


async def crawl(deps: Deps, kind: RecordType) -> None:
    crawler = Crawler(deps.db, deps.llm, deps.clock, kind, TASK, deps.settings)
    for out in await crawler.crawl_pending(parallel=2):
        print(out.slug, out.status, out.reason)
```

What `Crawler` does with a site, and which module to look in:

1. `session.preflight`: open the page, headless, then headed if it looks blocked.
2. `platforms.known_platform`: the task's `recipe`, or Workday, Phenom, Eightfold. No model needed.
3. `explore.explore`: otherwise a model works through a few tools. The tools read the evidence
   (`network`, `page`, `evidence`), and the model mostly confirms it. The result is `Findings`.
4. `pagination.check_pagination`: page 2 is really loaded and must differ.
5. `render.render`: fills a template if the findings fit one. Else `generate.write_script`: the model
   writes the script, up to `CRAWL_MAX_ATTEMPTS` times, seeing what failed.
6. `generate.validate`: guard, a real run, checks of records and links, and a model's look at a sample.
7. Accepted: version, records, site and review item change in one transaction.

- `CrawlOutcome.status`: `accepted`, `needs_review`, `failed` (not the site's fault, tried again),
  `skipped`.
- A site that already works keeps its script when a new crawl fails or finds far fewer records. Only
  a review item is opened.
- A pending site whose crawls fail three times in a row goes to review (`repeated_failures`).
- Cost per site is bounded by `CRAWL_MAX_STEPS` and `CRAWL_TOKEN_BUDGET`. `CrawlRun` records tokens,
  steps, findings and the reason: look there first when a site fails, then at
  `ScraperVersion.validation_report`.
- `oneshot.request_text` is for a site already seen in a browser and a model that works on its own: it
  puts the `PageSource`, why simpler ways failed and the script contract in one text. `try_script`
  guards, runs and checks the script that comes back; `Tried.problem` says what is wrong with it.
  A request says that the model can't run the script. If it has a way to get it run, say so in
  `testing`, and in `deliver` how.
- `handoff.ScriptRepo` carries such requests through a private GitHub repository that a coding agent
  watches: `ask` files one as an issue, `answer` says what came of it, and `finish` closes it. Store the
  issue's number. The token needs read and write access to that repository's contents, issues and
  pull requests only. Its `AsyncFetcher` must not retry. A script counts at once, or with
  `merged_only` once a person merged it. It reads the newest 100 pull requests.
  To let the agent correct a script in place, run each commit of its open pull request and `report`
  how it did: the text goes to `results/<issue>/<commit>.md` on the default branch, where the agent
  can wait for it with git alone. `reports` says which commits have one, so none is run twice.
- What a page says never decides what is safe. The tools refuse sign-in, apply, upload and posting
  forms, whatever the model asks for.

## `lynxlib.listing`

Finds the records that a site lists ("all courses") and reads all pages of the list, by rules and
without a model: as arrays in the page's JSON, as schema.org data, or as repeated links. It suits many
sites that no known platform serves. The subject's words come in as `ListingRules`.

```python
import re

from lynxlib.fetch import AsyncFetcher
from lynxlib.listing.reader import ListingReader, NoListing
from lynxlib.listing.rules import KeyField, ListingRules, Record

NOUNS = r"courses?|class(?:es)?"
RULES = ListingRules(
    nouns=NOUNS,
    record_word=re.compile(rf"(?<![a-z])(?:{NOUNS})(?![a-z])", re.I),
    section_word=re.compile("course|learn|study", re.I),
    record_key=re.compile("course|class", re.I),
    other_path=re.compile("blog|news|event|categor", re.I),
    listing_link=re.compile(rf"\b(?:view|see|all)\b.*\b(?:{NOUNS})\b", re.I),
    listing_path=re.compile(r"(?:^|/)(?:courses|classes)/?$", re.I),
    list_title=re.compile(rf"^\d+\s+(?:{NOUNS})\b", re.I),
    id_field="course_id",
    id_keys=("courseid", "id"),
    fields={"location": KeyField(("location", "city"), "place"), "start": KeyField(("startdate",))},
    evidence_fields=(frozenset({"location"}), frozenset({"start"})),
)


async def courses(http: AsyncFetcher, url: str) -> tuple[list[Record], bool]:
    reader = ListingReader(http, url, RULES)
    try:
        found = await reader.find(await reader.page(url))
    except NoListing:
        return [], False
    return found.records, found.complete
```

- `find` looks on the page, then behind up to 3 links that may lead to the listing, then in the
  sitemap. A record has "title", "url", the id field, the fields it could read, and "description" when
  the listing holds the whole text. **From a sitemap it has only "url" and the id.** Read a record's own
  page for the rest: `documents.dom.main_html` gives its content.
- `complete=False` means that records may be missing: pass it on to `records.sync`. The site's own count
  is `found.total`.
- An array is taken only with three signs of the subject (see `ListingRules`). When a site is missed, see
  what `find.best_listing(Page.of(source), source.replies, RULES)` gives, and add a key name or a sign.
- Subclass `ListingReader` to fetch in another way (`page`, `reply`), to stop where `elsewhere` finds
  that a known platform holds the records, or to choose among a sitemap's addresses (`wanted`).
- To read what a browser saw, give `find` a `PageSource` from `listing.rendered`, with its `replies`: the
  request behind the list is then repeated over plain HTTP.
- It parses in the event loop: about 6 ms a page, over 200 for a very large one.

## `lynxlib.listing.rendered`: pages that need a browser

For a site whose list appears only once its JavaScript has run. `PagePool` shares one Chromium among a
few pages at a time. A page gives its HTML and frames and the JSON it loaded, each reply with the request
that got it, so that you can repeat that request instead of clicking. Needs the `browser` extra.

```python
import json
from dataclasses import replace

from lynxlib.listing.rendered import PagePool


async def names(url: str) -> list[str]:
    pool = PagePool(parallel=2, user_agent="AcmeBot/1.0", locale="en-GB")
    try:
        async with pool.page(url, nouns="events?|concerts?") as page:
            await page.open(url)
            first = page.replies[0]  # as `(await page.frames())[0].replies` has it too
            body = json.dumps({**json.loads(first.body or "{}"), "page": 2})
            second = await page.fetch(replace(first, body=body))
            return [e["name"] for e in first.data["items"] + second["items"]]
    finally:
        await pool.aclose()
```

- `open` raises the `FetchError`s of a plain request, `frames` a `BlockedError` for a check for robots. A
  browser that died is an `UnreachableError`; the next page starts a new one.
- `more(page, skip)` scrolls down and presses "load more", "next" or the number after `page`. Compare the
  list before and after: call it with a higher `skip` when a press brought nothing.
- `replies` holds only JSON with a list of objects or a long text, the newest 150; `requests` holds every
  address asked for. Both start anew with each `open`.
- The page stays on the registered domains it is opened on, and where `may_open(url)` is true. A proxy
  refuses addresses that are not public, except hosts in `private_hosts`, and ports other than 80 and 443
  off the site's own domain.
- Not for scraper scripts, which have `ctx.page`, nor for a model that explores: that is `agent.session`.
- It runs Playwright's headless shell (`playwright install --only-shell chromium` is enough). Scripts and
  the agent need the full Chromium (`playwright install chromium`).
- Without user namespaces, as in many containers, Chromium runs without its own sandbox, with a warning
  in the log. The proxy and an environment without secrets remain.

## `lynxlib.review`

At most one open item per site; a repeat raises `occurrences`. `open_reviews(s, items, now)` opens many
in one statement and leaves the sites' status alone; `resolve_reviews(s, site_ids, ...)` resolves many. `list_open_items(db)`,
`resolve_item(db, id, by=..., note=..., now=...)`, `void_site(db, slug, by=..., now=...)`. Resolving an
item does **not** put the site back to work. Do that with `Crawler.crawl_site(slug)` (which resolves
the item itself) or `versions.activate_version`.

## Known limits

- Scripts are contained by the layers above, not by an operating-system account of their own.
- "Load more" and infinite scroll inside an iframe act on the outer page.
- A crawl whose process is killed keeps its site claimed for `CRAWL_TIMEOUT_S` + 15 minutes.
- A site that searches by POST needs a script written by hand, in browser strategy.
- Sites behind a sign-in or captcha go to review; they are not worked around.
- On Linux, a headed browser without a display needs Xvfb. That path has not been run yet.
