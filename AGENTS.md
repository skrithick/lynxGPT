# LynxGPT

LynxGPT is a platform for students of NIT Trichy: answers from scraped institute data, notice
updates and job tracking. This file is context for AI coding tools. Read it first, then only the
page of `docs/lynxlib/` that covers what you are working on.

**`docs/guidelines.md` is binding. Read it before you write or change any code here.**

| Page | Read it when |
| --- | --- |
| [guidelines](docs/guidelines.md) | always: how apps use the library, and how to extend it |
| [architecture](docs/architecture.md) | adding an app, a route, a table or `server.py` |
| [NITT app](docs/nitt.md) | working on the NITT app, or running it |
| [Jobs app](docs/jobs.md) | working on the Jobs app, or running it |
| [Jobs API](docs/jobs-api.md) | working on the Jobs app's routes |
| [Monitoring](docs/monitoring.md) | setting up Logfire, changing a dashboard or alert, or logging something new |
| [Pages](docs/jobs-design.md) | changing the look of `jobs/web/`, `nitt/web/` or `lynxlib/web/ui/` |

## State of the repository

- `lynxlib/`: the shared library.
- `nitt/`: the NITT app (institute data). `server.py` serves it under `/api/nitt`, and its page, from
  `nitt/web/`, at `/nitt/`.
- `jobs/`: the Jobs app (scraped job openings), under `/api/jobs`. Its pages are in `jobs/web/`, served
  at `/jobs/` and `/jobs/admin/`. Its chat and AI search are left out by the owner's decision.
- Account routes (`/api/auth`) come from `lynxlib.accounts.routes`, for all apps.
- `frontend/`: the new website for both apps, a separate React app that only calls `/api` and asks for one
  sign-in for all of Lynx. See [its README](frontend/README.md). When a route's answer changes, change its
  `src/lib/types.ts` and `mock/` too. The pages above stay until the owner decides.
- NITT's tables may be in a database of their own, `NITT_DATABASE_URL`; accounts and jobs are in
  `DATABASE_URL`. See [Data](docs/nitt.md#data).
- `migrations/`: Alembic migrations. `tests/`: `lynxlib/`, `nitt/`, `jobs/` and shared fixtures.
- What the pages of both apps share (colours, controls, signing in, the text from an API made safe to
  show) is in `lynxlib/web/ui/`, served at `/ui/`. `/` leads to `/jobs/`.
- The pages of both apps and the Docker files exist because the owner asked for them. NITT has no
  dashboard. Do not add more unasked.

## Rules in short

1. Apps import `lynxlib`. `lynxlib` never imports an app, and the apps never import each other.
2. Nothing in `lynxlib` knows what it is used for. An app passes in its tables, fields, prompts,
   site rules and wording. The words "nitt", "job" and "notice" may not even occur in it
   (`tests/lynxlib/test_boundaries.py` checks). Say "record", "item", "page" or "listing".
3. Apps are built only from `lynxlib`. If it lacks something, extend the library in neutral terms,
   without changing what existing calls do, and update its docs in the same commit.
4. Only `lynxlib/llm/client.py` talks to a model provider. Everything else takes an `LLMClient`.
5. No database transaction or connection is held during a network call, a model call or a script,
   except the connection of `db.exclusive`, whose transaction holds a lock and writes nothing.
   Do the slow work first, then write in one short transaction.
6. `db.session()` is for writes, `db.read()` for reads (autocommit).
7. Time comes from the `Clock` passed in, never from `datetime.now()`. All times are aware, in UTC.
8. Model tokens and OCR credits cost money. Skip unchanged content, reuse vectors, and make
   anything that embeds in bulk an explicit command or flag.
9. Secrets live in `.env` only, which is git-ignored. Never print, log or commit them, and never put
   provider or driver error text in front of users: it can quote keys and URLs.
10. Do not run `lynx db upgrade`, a crawl, a re-embed or anything else that writes to the configured
    database or spends credits unless the person you work for asked for it.

## Which block do I need?

| I need to | Use | Page |
| --- | --- | --- |
| read settings, raise typed errors, log, get the time, pace calls | `lynxlib.core` | [foundations](docs/lynxlib/foundations.md) |
| wire everything together (`Settings`, `Deps`, `build_deps`) | `lynxlib.deps` | foundations |
| query Postgres, define tables, migrate | `lynxlib.db` | foundations |
| cache a value, rate-limit, count | `lynxlib.cache` | foundations |
| serve HTTP, guard a route, return errors | `lynxlib.web` | foundations |
| report a run, a source or a size to monitoring | `lynxlib.telemetry` | foundations |
| add a `lynx` command | `lynxlib.cli` | foundations |
| call a model, stream, embed, offer tools, fake a model | `lynxlib.llm` | [llm](docs/lynxlib/llm.md) |
| fetch a page or an API politely, from one site or thousands | `lynxlib.fetch` | [content](docs/lynxlib/content.md) |
| discover all pages and PDFs of a site | `lynxlib.crawl` | content |
| turn HTML or PDF into text, OCR, parse dates and salaries | `lynxlib.documents` | content |
| keep files in a bucket | `lynxlib.storage` | content |
| chunk, embed and answer questions with citations (RAG) | `lynxlib.retrieval` | content |
| store scraped, structured records and log their changes | `lynxlib.records` | [records](docs/lynxlib/records.md) |
| search those records by filter, keyword and meaning, or from a fast local index | `lynxlib.search` | records |
| a chat with history and tools, or "search and pick" | `lynxlib.chat` | records |
| saved searches, daily email digests, and notifications on the website with what was read | `lynxlib.alerts` | records |
| accounts, bearer tokens, sign-in guards | `lynxlib.accounts` | records |
| list the sites to scrape (YAML to table) | `lynxlib.registry` | [scraping](docs/lynxlib/scraping.md) |
| run scraper scripts safely, on a schedule | `lynxlib.scripts` | scraping |
| read a site's listing by rules, or in a browser, without a model or a script | `lynxlib.listing` | scraping |
| have a model explore a site and write its scraper | `lynxlib.agent` | scraping |
| queue failures for a person | `lynxlib.review` | scraping |

The library's environment variables are in [settings](docs/lynxlib/settings.md); an app's own are
on its page. How to test, and what fakes exist, is in [testing](docs/lynxlib/testing.md).

### Pairs that are easy to confuse

- **`crawl` or `agent` + `scripts`?** `crawl` walks a whole site breadth first and keeps a list of its
  pages: for prose to answer questions from. `agent` studies one listing page and writes a script
  that returns structured records: for lists of like things.
- **`listing` or `agent` + `scripts`?** `listing` reads any site with one set of rules, at once and at
  no cost, but only lists of a common form. `agent` spends model tokens once per site and copes with
  odd ones.
- **`retrieval` or `records` + `search`?** `retrieval` cuts long texts into chunks, and a model
  answers from them with citations. `records` + `search` keep one row per thing, with filters,
  a change log and one vector per row.

## Commands

Python 3.12, managed with `uv` only (no pip). Docker is for the server only.

```sh
uv sync                                  # install, dev tools included
uv sync --extra browser                  # production install that runs scraper scripts
uv run playwright install chromium       # once, for browser scripts, the agent and their tests
uv run pytest tests/lynxlib/test_cache.py    # one file; the whole suite takes many minutes
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run lynx --help
uv run python server.py                   # the web server, on 127.0.0.1:8000
uv run lynx db upgrade                   # writes to DATABASE_URL; works from the repository only
```

## Conventions

- mypy strict and ruff must pass. Lines are at most 100 characters.
- Public things have one short docstring that says what the signature does not. Comments explain
  why, not what.
- Dependencies are passed in as arguments (`db`, `llm`, `cache`, `clock`, `settings`). There are no
  globals, and importing a module opens nothing.
- `Settings` imports every block's `settings.py`. So a block's `__init__` must not import its
  tables. `records`, `search`, `chat`, `alerts`, `accounts`, `registry`, `review` and `agent`
  therefore re-export nothing, nor does `listing`: import from the module, as in
  `from lynxlib.records.sync import sync`. `cache`, `crawl`, `db`, `documents`, `fetch`, `llm`,
  `retrieval`, `scripts` and `storage` do export their main names.
- Log with `get_logger("component").info("noun.verb", "Sentence", key=value)`.
- When you change a block, update its page here in the same commit.
  `tests/lynxlib/test_docs.py` checks that settings, blocks and imports in these pages exist.

## Not proven yet

Tests cover the library and both apps, but with fakes and local servers. The NITT app has run for real:
crawl, OCR, bucket, embeddings and answers. So have the Jobs app's scraping and formatting. Never run
against the real thing so far: SMTP, the agent on a live site, scripts asked for through GitHub, the
Docker image, monitoring with Logfire, and the React app on the real Jobs database. Expect to adjust when they first are. Known limits
are listed at the end of each page. [handoff.md](handoff.md) says what changed last, and what is open.
