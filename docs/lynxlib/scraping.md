# Scraping records: registry, scripts, agent, review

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
```

`sync_sites(db, load_sites_file(path), default_interval=..., now=...)` adds and updates, never deletes.
Renaming a site makes a new one. A new URL makes it pending again. `Site.status` is `pending`,
`active`, `needs_review` or `disabled`.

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
- Nothing here schedules: call it from cron or a loop. Several processes may, since a site is claimed
  by its `running` row. **All processes need the same timeouts**, from which the age of a dead claim is
  computed.
- `versions`: `list_versions`, `activate_version` (roll back, and make the site active again),
  `void_version`.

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
- What a page says never decides what is safe. The tools refuse sign-in, apply, upload and posting
  forms, whatever the model asks for.

## `lynxlib.review`

At most one open item per site; a repeat raises `occurrences`. `list_open_items(db)`,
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
