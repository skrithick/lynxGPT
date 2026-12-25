# NITT app

Answers questions from the notices and site pages of nitt.edu, and lists them. It is built on
`lynxlib`, in `nitt/`, and served by `server.py` under `/api/nitt`. Its page, `nitt/web/` at `/nitt/`,
has a question box and the list of notices, and needs no sign-in. Setup, settings and how to
start the server are in the [README](../README.md). Coming from the earlier backend (geese)? Read
[switching](#switching-from-the-earlier-backend-geese) first.

Nothing has run against the real services yet (model, OCR, bucket, nitt.edu itself): tests use
fakes. Start with `crawl --max-pages 20` and `ingest-site --max-pages 20`, and check one scan of
more than 10 pages. Notices have no limit: the first `ingest-notices` or `refresh` processes every
notice on the list, for model and OCR credits.

## Routes, under `/api/nitt`

| Route | Access | Body → answer |
| --- | --- | --- |
| `POST /query` | open | `{question, history: [{question, answer}]}` → `{answer, sources: [{type, title, url}]}` |
| `GET /notices` | open | all notices, newest first by publication date, undated last |
| `GET /notices/{id}` | open | `{notice, versions}`, versions with their text, oldest first |
| `GET /pages`, `GET /pages/{id}` | open | site pages, last checked first |
| `POST /crawl` | admin token | `{pages_found}`: the size of the whole sitemap |
| `POST /ingest` | admin token | notices: `{new, changed, unchanged, failed}` |
| `POST /ingest/site` | admin token | pages: `{scraped, unchanged, skipped, failed}` |
| `POST /flush` | admin token | `{tables_cleared, objects_removed, storage_error, sitemap_reset}` |

- The admin token is the `X-Admin-Token` header, equal to `ADMIN_TOKEN`.
- The routes take no options: `--max-pages` and `--redo-scans` exist only as commands.
- `type` of a source is `notice` or `page`. Times are UTC, written without a time zone.
- A question has 1 to 1,000 characters. The history may have any length: only the last 3 turns are
  read, and a turn that is odd or incomplete is read as far as it goes.
- A `current_hash` or `content_hash` that starts with `incomplete:` marks a document that still
  needs converting.

The flush answer is 200 even when it could not do everything. The tables are cleared in any case.

- `sitemap_reset: false`: the sitemap file could not be emptied.
- `storage_error` not null: stored files may be left.
- `objects_removed`: how many files were deleted. It is null when the files were listed but not
  all could be deleted, so the number is not known.

In the last two cases of trouble, flush again.

## Errors

Every error is `{"error": {"code", "message", "details"?}}`.

| Status | Code | When |
| --- | --- | --- |
| 400 | `usage` | a question of spaces only |
| 401 | `unauthorized` | a guarded route without the right token |
| 403 | `forbidden` | a guarded route while `ADMIN_TOKEN` is empty |
| 404 | `not_found` | no such notice or page |
| 409 | `conflict` | an update while another one runs, from the server or a command |
| 413 | `too_large` | a question whose body is over 1 MiB |
| 422 | `invalid` | a wrong body: no question, one over 1,000 characters, an id that is no number |
| 429 | `rate_limited` | too many questions (see [limits](#limits-on-questions)); `Retry-After` says when to ask again |
| 429 | `llm_quota`, `llm_rate_limited` | the model provider's limit |
| 502 | `llm_error`, `storage`, `crawl` | a model call, the bucket or the crawl failed |
| 502 | `fetch`, `fetch_http`, `fetch_blocked`, `fetch_unreachable` | the notice list cannot be read |
| 503 | `config`, `llm_disabled`, `llm_unconfigured`, `llm_auth` | a setting or a key is wrong |
| 503 | `unavailable` | the database was lost during an ingest |
| 504 | `llm_timeout` | the model took too long |
| 500 | `internal` | anything else, a database that cannot be reached included |

A failed model call, crawl or site read shows one fixed sentence; the detail is in the server's
log. On the open routes a `config` or `llm_*` error does not name the setting either.

## Commands

Each is `uv run lynx nitt <command>`, run from the repository.

| Command | Does | Options |
| --- | --- | --- |
| `crawl` | adds the site's new pages to the sitemap | `--max-pages N` |
| `ingest-site` | fetches the sitemap's pages and stores them | `--max-pages N`, `--redo-scans` |
| `ingest-notices` | fetches the notice list and every notice on it | `--redo-scans` |
| `refresh` | `crawl`, then `ingest-site`, then `ingest-notices` | `--max-pages N`, `--redo-scans` |
| `flush` | deletes the stored notices, pages and files | `--yes` |
| `reembed` | embeds again what another model embedded | |

- `--max-pages N`: at most N new pages (for a crawl: not in the sitemap; for an ingest: not in the
  database, and stored pages are not checked again). Notices are not limited. Without it a crawl
  stops at `CRAWL_MAX_PAGES`.
- For a full crawl set `CRAWL_MAX_DEPTH=5` and `CRAWL_MAX_PAGES=5000`: the library's defaults (3 and
  1,000) leave out deeper pages. What is not fetched at all is in `nitt/rules.py`. A PDF is fetched
  if its address or the text of a link to it says that it is of use ("syllabus", "fee", ...).
- `--redo-scans`: reads unchanged scans again and tries given-up ones. It is free where a
  conversion is stored, and costs OCR credits where not. A notice whose text comes out different
  gets a new version.
- `ingest-site` without a sitemap (no crawl yet, or run from another directory) stores nothing and
  exits 0.
- `flush` deletes only with `--yes`; without it, it says what it would delete and exits 2.
- `refresh` stops at the first step that fails with an error. Failed items do not stop it.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | done; a few failed items are normal and are tried again next run |
| 1 | failed: another update is running, a database, model, storage or crawl error, an incomplete flush, or a bad ingest (below) |
| 2 | a wrong argument, a missing or unusable setting, or `flush` without `--yes` |
| 3 | model calls are off or `LLM_API_KEYS` is empty |

An ingest is bad when more items failed than were handled (new, changed, unchanged or stored), or
when the notice list gave no usable link. With `--max-pages`, only pages not yet stored are tried,
so old dead links alone can give 1.

### Schedules

Run `ingest-notices` on its own and often, beside a daily or weekly plain `refresh`. In `refresh`
the notices come last, so a failed crawl, a storage error or a slow site means none that day. An
update that starts while another one runs is refused (exit 1) and waits for its next turn.

## What an update does

Only one update (crawl, ingest, refresh, flush, reembed) runs at a time, against every process that
uses the database. One that stops partway leaves whole items only, and the next run goes on.

1. It checks the model's settings and the bucket before the first item, so that a wrong setting
   costs nothing. The bucket is created if missing.
2. An unchanged document is neither converted nor embedded. Rows of the earlier backend count as
   unchanged.
3. A scan or a page built by JavaScript is converted by Firecrawl. A complete conversion is stored
   under `converted/` before anything is embedded, and looked up there first, so it is paid for
   once. A scan is read whole unless `FIRECRAWL_MAX_PAGES` says otherwise. One read under a cap
   counts as complete, and its conversion is kept apart: after lifting the cap, `--redo-scans` reads
   it whole, for credits.
4. Then the raw file is uploaded (under `notices/` or `pages/`), unchanged chunks keep their
   vectors, and one short transaction writes the row, the version and the chunks.

Up to `NITT_INGEST_AT_ONCE` items (default 4; 1: one by one) are at steps 3 and 4 at the same time;
the database is written one item at a time, in the order of the list, so what is stored does not
depend on it. Lower it if the model provider refuses calls for their rate, or set
`LLM_EMBED_DOCS_PER_MINUTE`.

Without a Firecrawl key, without credits, or after a failed conversion, the local text is stored and
the row is marked `incomplete:`. A later run converts it, and embeds again only then. If Firecrawl
cannot read a particular document in 3 runs, it is not sent again until `--redo-scans`. The count is
kept under `converted/`. A notice with no text yet, such as a scan not yet converted, is stored
under its title, so that it is among the latest notices; a page like that likewise, if it has a
title.

### What stops a run

Items already started are dropped, and conversions already sent are waited for and kept, which can
take a few minutes. Ctrl+C does not wait.

- A missing or refused model key, model calls switched off.
- A used-up quota that the provider names as one: a daily limit, `insufficient_quota` or status 402.
- 5 items in a row that fail on a model call, whatever the provider's words (some word a used-up
  quota like a passing rate limit). Any item handled in between, unchanged ones too, starts the
  count again.
- A missing or unusable setting, or a vector of the wrong width.
- A storage failure, except a file too large for the bucket (below).
- A database that can no longer be read.
- For notices, a notice list that cannot be fetched.

Anything else (a rate limit or timeout that outlasts the retries, a broken file) fails that item:
it is logged, counted as `failed` and tried next run. Running out of Firecrawl credits or a
refused Firecrawl key does not stop a run; documents stay incomplete.

### Items that are left out or fail

- A file larger than the bucket accepts fails that item, on every run, until the bucket's limit is
  raised.
- A link to a host outside nitt.edu is not fetched. A page like that counts as `skipped`; a notice
  like that is only logged. Neither counts as failed.
- A linked PDF of a notice that is gone (404, 410), damaged or outside nitt.edu is left out with a
  warning. Another error on it fails the whole notice.
- An error page served as 200 is never stored. A file that is neither HTML nor PDF fails.
- Notice pages are left to the notice ingest: the site ingest skips the notice lists and what was
  found through them.
- The notice ingest reads only the current list. What is found only through `previous_notices/` is
  read by neither ingest, as in the earlier backend.

### Flush and reembed

- `flush` deletes the four tables' rows, empties the sitemap and deletes the files under `notices/`
  and `pages/`. It keeps `converted/`: those conversions were paid for. It also drops cached
  answers. The database is cleared even if the files cannot be deleted.
- After a flush every notice is new again. Its version history and `first_seen_at` are gone,
  everything is embedded again, scans with no conversion under `converted/` are paid for again, and
  a frontend that listens for new notices sees all of them.
- `reembed` embeds the stored chunk texts that another model embedded, in batches that are each
  kept, then rebuilds the vector index. It reads no documents. Searches wait during the rebuild.

### Monitoring

With `NEW_RELIC_LICENSE_KEY` set, each run of `ingest-notices` and `ingest-site` sends an `IngestRun`
event to New Relic: `table` (`notice` or `sitepage`), `status` (`ok`, or `failed` for a run that
stopped, with its `error_type`), `duration_s` and the run's counts (`new`, `changed`, `unchanged`,
`failed`, `skipped`). Failed items, left-out attachments, given-up conversions and an empty list of
notices are logged with `log.failure`, so they arrive as `AppError` events with their kind. See
`lynxlib.telemetry` in [foundations](lynxlib/foundations.md).

## Answers

- Only cited sources are listed, renumbered to match the text. With nothing found, the answer is "I
  don't have enough information to answer that."
- A PDF stored from several addresses gives each passage once, under one of them. Pages are not
  compared: some that are built by JavaScript look alike before they are rendered.
- A question about the latest notices also gets the opening of the 8 newest, by publication date.
- A follow-up is rewritten into a search query with one small extra model call.
- Answers are cached for `ANSWER_CACHE_TTL_S` (a day), by question, shortened history, day, the
  version of the stored content and the model. Differently worded questions never share an answer.
  An answer that cites nothing is not cached.

### Sharing model keys with the Jobs app

Both apps use `LLM_API_KEYS`, and a provider often counts a quota per model. The Jobs app formats
texts in bulk and can use up a daily quota, after which questions here fail with `llm_quota`. To
keep one for answers, list only other models in `LLM_MODELS`: the bulk work then uses those, while
answers always come from `LLM_MODEL` and never wait for `LLM_KEY_RPM` or `LLM_KEY_TPM`.

### Limits on questions

| Variable | Default | |
| --- | --- | --- |
| `NITT_QUESTIONS_PER_MINUTE` | `30` | per IP address; 0: no limit |
| `NITT_QUESTIONS_PER_DAY` | `5000` | of everybody together, by UTC day; 0: no limit |

- Cached answers count too. A question refused for the first limit does not count for the second.
- Students behind one campus or hostel network share an address, and so its limit. Raise it if they
  are refused.
- Behind a proxy set `TRUST_PROXY_HEADERS=true`, or everybody counts as one address.
- With `REDIS_URL` the counts are shared by all server processes and outlive a restart. Without it
  each process counts for itself.

### How long answers take

Each question logs a `retrieval.timing` line with its steps in milliseconds; see
[content](lynxlib/content.md).

## Data

| Table | Columns |
| --- | --- |
| `notice` | `id`, `canonical_url` (unique), `title`, `published_at`, `current_hash`, `version_count`, `first_seen_at`, `last_checked_at` |
| `noticeversion` | `id`, `notice_id`, `version_no` (unique per notice), `content_hash`, `raw_snapshot_key`, `text`, `created_at` |
| `sitepage` | `id`, `url` (unique), `title`, `content_type`, `snapshot_key`, `content_hash`, `last_scraped_at` |

- Names, columns and hashes are those of the earlier backend, so its rows stay valid.
- Chunks and vectors are the library's `chunk` table: corpus `nitt`, sources `notices` and
  `site_pages`.
- Stored times are naive UTC. "Today" is that of `Asia/Kolkata`.
- The list of pages the crawl found is a file, `NITT_SITEMAP_PATH` (default `data/sitemap.json`,
  relative to the working directory).
- Migration 0003 creates a table only if it is missing and turns on row level security. Where
  Supabase's roles `anon` and `authenticated` exist, browsers may read `id`, `title`,
  `canonical_url`, `published_at` and `first_seen_at` of `notice`, and Realtime announces new rows.
  Its downgrade leaves the tables alone.

## Modules

| Module | Holds |
| --- | --- |
| `models.py` | the three tables |
| `rules.py` | site addresses, `CrawlRules`, the check for an error page served as 200 |
| `parse.py` | links of the notice list, attachments, a notice's heading |
| `settings.py` | `NittSettings` |
| `app.py` | `Nitt`: deps, store, corpus, fetcher and converter in one object; building it connects to nothing |
| `ingest.py` | `ingest_notices`, `ingest_site`, without the lock |
| `operations.py` | `crawl`, `update_notices`, `update_site`, `refresh`, `flush`, `reembed`, `stored_counts` |
| `answers.py` | the prompts, the "latest notices" rule, `build_answerer` |
| `routes.py`, `cli.py` | thin, over the above |

## Known limits

- An update started over HTTP runs inside its request. If the client disconnects it carries on: a
  retry gets 409, and the summary never reaches the client (an ingest logs its counts). Prefer the
  commands for long updates.
- Stopping the server waits until a running update has finished, which can take many minutes. A
  second Ctrl+C ends it at once. An ingest then leaves whole items only; an interrupted flush is
  finished by running it again.
- The list routes return every row at once.
- The sitemap is a local file. Run the server and the commands from the same directory, on the same
  machine, or they see different lists.
- A database that accepts reads but refuses writes does not stop a run: items are converted and
  embedded, then fail to be stored.
- Notices and pages that leave the site are never removed. Only `flush` deletes.

## Switching from the earlier backend (geese)

These steps **write to the real database and cost credits**. A person starts them, not a tool on
its own.

### Before

1. Stop the old backend. It does not take the lock that keeps updates apart.
2. Back up the database and the bucket, and keep the old `data/sitemap.json`. Copy it to the same
   place here to keep the list of pages.
3. Rename the settings (below). **A name that is not known is ignored without a message.**
4. **Unset `FIRECRAWL_MAX_PAGES`, or set it to 0.** The old setup used 10, so long scans were cut
   off. A scan read under a cap counts as complete, and stays cut until `--redo-scans`.
5. Compare the live tables `notice`, `noticeversion`, `sitepage` and `chunk` with migrations 0002
   and 0003. A table that exists is left as it is, whatever its columns. pgvector 0.8 or newer is
   needed.
6. `DATABASE_URL` starts with `postgresql://` (or `postgres://`), without a driver such as
   `+psycopg2`. On Supabase use the session pooler, port 5432.

### Settings

| Old | New |
| --- | --- |
| `GEMINI_API_KEYS` | `LLM_API_KEYS` |
| `GEMINI_CHAT_MODEL` | `LLM_MODEL` |
| `GEMINI_EMBED_MODEL` | `LLM_EMBED_MODEL` |
| `GEMINI_EMBED_DIM` | `LLM_EMBED_DIM` (must be 768) |
| `LLM_NUM_RETRIES` | `LLM_MAX_RETRIES` |
| `LLM_COOLDOWN_SECONDS` | `LLM_KEY_COOLDOWN_S` |
| `LLM_ROUTING_STRATEGY`, `LLM_ALLOWED_FAILS` | gone |
| `EMBED_SECONDS_PER_CHUNK` | `LLM_EMBED_DOCS_PER_MINUTE` = 60 / the old value, rounded down, at least 1 (1.5 → 40). 0 stays 0: no pacing |
| `SCRAPY_MAX_PAGES` | `CRAWL_MAX_PAGES` |
| `SCRAPY_MAX_DEPTH` | `CRAWL_MAX_DEPTH` |
| `SCRAPY_RELEVANCE_THRESHOLD` | `CRAWL_THRESHOLD` |
| `SCRAPY_MAX_NEW_PAGES` | gone: `--max-pages` |
| `SCRAPY_URL_PREFILTER_ENABLED` | gone: the URL rules always apply |
| `SITEMAP_PATH` | `NITT_SITEMAP_PATH` |
| `DEBUG_DASHBOARD` | gone, with the dashboard |

`DATABASE_URL`, `STORAGE_*`, `CORS_ORIGINS`, `CHUNK_MAX_TOKENS`, `RAG_TOP_K`, `RAG_MAX_DISTANCE`,
`RAG_TEMPERATURE`, `FIRECRAWL_API_KEY`, `FIRECRAWL_REQUESTS_PER_MINUTE` and
`PDF_MIN_CHARS_PER_PAGE` keep their names. New: `ADMIN_TOKEN` for the guarded routes.

The old backend did not check nitt.edu's TLS certificate; this one does. If fetches fail on the
certificate, set `FETCH_VERIFY_TLS=false`.

If two deployments share one Redis, give each database its own `REDIS_PREFIX`.

### Order

```sh
uv run lynx db upgrade
uv run lynx nitt refresh        # or ingest-site and ingest-notices
uv run lynx nitt reembed
```

- The old vectors are not searched: they do not say which model made them. After the upgrade, search
  finds only what the ingest stored or changed. Questions about the latest notices still get the
  openings of the 8 newest. The rest is found again once `reembed` has finished.
- `reembed` can be interrupted and run again.
- Old documents count as unchanged, with two exceptions. A PDF with a text layer may get one extra
  version, because a newer PDF reader can extract its text a little differently. A notice with an
  attached PDF outside nitt.edu gets a new version without that text.
- Scans that the old backend cut at 10 pages, or stored without OCR, stay so. `--redo-scans` reads
  them again; on old data that costs credits for every scan. A notice that the old backend stored
  without any text is not among the latest notices until then, or until it changes.
- Pages built by JavaScript that it stored without conversion stay so too. `--redo-scans` does not
  reach them: it reads only scans again.

### What costs credits

- Model: `reembed` embeds every old chunk; an ingest embeds new and changed text; every question not
  in the cache; `CRAWL_THRESHOLD=high` asks about undecided pages.
- Firecrawl: new and changed scans (by page) and pages built by JavaScript; `--redo-scans`.

### What clients must change

| Old | Now |
| --- | --- |
| `/query`, `/api/query` | `/api/nitt/query` |
| `/notices`, `/pages`, `/crawl`, `/ingest`, `/ingest/site`, `/flush` | the same, under `/api/nitt` |
| `/docs` | `/api/docs`; `/api/health` is new |
| anyone may crawl, ingest and flush | they need `X-Admin-Token` |
| `{"detail": ...}` | `{"error": {"code", "message"}}`, with the statuses above |
| any question | 1 to 1,000 characters |
| lists in no set order | newest first |
| `/ingest` answers `{new, changed, unchanged}` | and `failed` |
| `flush` deletes every file in the bucket | only `notices/` and `pages/` |
| `storage_error` quotes the provider | it does not; `objects_removed` can be null |
