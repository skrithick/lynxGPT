# NITT app

Answers questions from the notices and site pages of nitt.edu, and lists them. It is built on
`lynxlib`, in `nitt/`, and served by `server.py` under `/api/nitt`. Its page, `nitt/web/` at `/nitt/`,
has a question box and the list of notices, and needs no sign-in; the React app in `frontend/` asks
for one before it shows anything. The routes themselves are open. Setup, settings and how to
start the server are in the [README](../README.md). It
starts from an empty database: nothing is carried over from the earlier backend (geese).

It has run against the real services since 2026-12-26: 118 notices and 2,776 pages are stored. For another
empty database, start with `crawl --max-pages 20` and `ingest-site --max-pages 20`, and check one scan of
more than 10 pages. Notices have no limit: the first `ingest-notices` or `refresh` processes every
notice on the list, for model and OCR credits.

## Routes, under `/api/nitt`

| Route | Access | Body → answer |
| --- | --- | --- |
| `POST /query`, `POST /query/stream` | open | `{question, history: [{question, answer}], summary}` → `{answer, sources: [{type, title, url}]}` |
| `POST /query/summary` | open | `{history, summary}` → `{summary}`: the turns, and those before them, in a few lines |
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
- A question has 1 to 1,000 characters. The history may have any length: only the last 6 turns are
  read, and a turn that is odd or incomplete is read as far as it goes. `history` and `summary` may
  be left out.
- A `current_hash` or `content_hash` that starts with `incomplete:` marks a document that still
  needs converting.

The flush answer is 200 even when it could not do everything. The tables are cleared in any case.

- `sitemap_reset: false`: the sitemap file could not be emptied.
- `storage_error` not null: stored files may be left.
- `objects_removed`: how many files were deleted. It is null when the files were listed but not
  all could be deleted, so the number is not known.

In the last two cases of trouble, flush again.

`POST /query/stream` sends server-sent events: `text` (`{"text"}`) for each piece of the answer as it
is written, then `answer`, the whole body of `/query`. The pieces are a preview: `answer` replaces
them, because it has the final source numbers. If the model breaks off, the last event is `error`
(`{"code", "message"}`); whatever fails before the first piece is an ordinary error.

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
| `ingest-notices` | fetches every current notice, and previous ones from 2025 on | `--redo-scans` |
| `refresh` | `crawl`, then `ingest-site`, then `ingest-notices` | `--max-pages N`, `--redo-scans` |
| `flush` | deletes the stored notices, pages and files | `--yes` |
| `reembed` | embeds again what another model embedded | |
| `worker` | looks for new notices now, then again and again, [until stopped](#schedules) | |

- `--max-pages N`: at most N new pages (for a crawl: not in the sitemap; for an ingest: not in the
  database, and stored pages are not checked again). Notices are not limited. Without it a crawl
  stops at `CRAWL_MAX_PAGES`.
- For a full crawl set `CRAWL_MAX_DEPTH=5` and `CRAWL_MAX_PAGES=5000`: the library's defaults (3 and
  1,000) leave out deeper pages. What is not fetched at all is in `nitt/rules.py`. A PDF is fetched
  if its address or the text of a link to it says that it is of use ("syllabus", "fee", ...).
- `--redo-scans`: reads unchanged scans again and tries given-up ones. It is free where a
  conversion is stored, and costs OCR credits where not. A notice whose text comes out different
  gets a new version.
- A page the sitemap lists under several spellings of its address (case, a "/" at the end, quoting)
  is stored once, under the one it has already, else the first. `rules.CLUTTER` names what is left
  out of a page's text. A file that is neither a page nor a PDF, whatever type it is sent as, fails.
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

`uv run lynx nitt worker` keeps the notices up to date for as long as it runs: it looks at once, then every
`NITT_NOTICES_EVERY_MINUTES` (default 120, at least 10), and half an hour after a failure. Run exactly one, beside the
server; Ctrl+C stops it. It stands still while the computer sleeps. In Docker it is a service of its own, with
the command `lynx nitt worker` and the same `.env`; `docker-compose.yml` does not have it yet.

It does the notices only. Run a plain `refresh` by hand or by a timer, weekly say, for the site's pages. In
`refresh` the notices come last, so a failed crawl, a storage error or a slow site means none that day. An
update that starts while another one runs is refused (exit 1) and waits for its next turn.

## What an update does

Only one update (crawl, ingest, refresh, flush, reembed) runs at a time, against every process that
uses the database. One that stops partway leaves whole items only, and the next run goes on.

1. It checks the model's settings and the bucket before the first item, so that a wrong setting
   costs nothing. The bucket is created if missing.
2. An unchanged document is neither converted nor embedded.
3. A scan or a page built by JavaScript is converted by Firecrawl. A complete conversion is stored
   under `converted/` before anything is embedded, and looked up there first, so it is paid for
   once. Of a PDF with text in which some pages have none but show something, only those pages are
   sent. A scan is read whole unless `FIRECRAWL_MAX_PAGES` says otherwise. One read under a cap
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
- The notice ingest reads every notice of the current list, then those of `previous_notices/` from
  2025 on (`is_recent_notice` in `rules.py`, by file name), each until it is stored whole. Older
  ones are read by neither ingest. If the previous list cannot be read, that is only logged.

### Flush and reembed

- `flush` deletes the four tables' rows, empties the sitemap and deletes the files under `notices/`
  and `pages/`. It keeps `converted/`: those conversions were paid for. It also drops cached
  answers. The database is cleared even if the files cannot be deleted.
- After a flush every notice is new again. Its version history and `first_seen_at` are gone,
  everything is embedded again, scans with no conversion under `converted/` are paid for again, and
  a frontend that listens for new notices sees all of them.
- `reembed` embeds the stored chunk texts that another model embedded, in batches that are each
  kept, then rebuilds the vector index. It reads no documents. Searches wait during the rebuild.

## Answers

- Only cited sources are listed, renumbered to match the text. With nothing found, the answer is "I
  don't have enough information to answer that."
- A PDF stored from several addresses gives each passage once, under one of them. Pages are not
  compared: some that are built by JavaScript look alike before they are rendered.
- A question about the latest notices also gets the opening of the 8 newest, by publication date.
  Any other also gets up to 3 passages on its matter from the notices of the last 90 days, ahead of
  the search's own (`CURRENT_*` in `nitt/answers.py`): the old ones would crowd them out. For the
  same reason it gets up to 3 from the regulations in force (`REGULATION*`), which are told from the
  older ones by their file name, and only from those of the programme that the question names. Should
  NITT name a new edition otherwise, change `_REGULATIONS` and `_PROGRAMMES`.
  They are also searched for in their own words (`_RENAMED`): a retest is now a "compensation
  assessment". The notices, the regulations and the whole corpus are searched side by side.
- A question about dates of the academic year (`wants_schedule`: exams, classes, vacations and so on)
  also gets the Academic Schedules of the sessions from five months back to one ahead, side by side
  with the others: up to four connections for such a question. They are told by the session and the
  programme in their title (`schedules_for`); with no programme named, those of B.Tech. and M.Tech.
  The Academic Calendars hold the same dates, but as grids whose text has lost its months. Should
  NITT title its schedules otherwise, change `_SCHEDULED`.
- The prompt asks for short answers, from the newest passage that applies, with nothing worked out by
  the model itself. An empty reply is asked for once more.
- In a file of class timetables, `spell_out` (`nitt/timetables.py`) puts each class under a heading
  and writes out its courses by day before the text is cut and embedded. Models got the lookup from
  slot letters to courses wrong. A day whose row is garbled in the PDF is marked not readable, and
  is only linked. The stored text of a notice stays as it was read.
- A follow-up is rewritten into a search query with one small extra model call. So is a question
  about oneself ("when are my exams?") once something was said before, and any question once the
  student spoke of themselves: else an MBA student is given the dates of M.Tech.
- A chat is remembered by the page, not by the server. The last turns are sent word for word (answers
  up to 800 characters). When 6 are answered, the React app has all but the last 2 summed up in the
  background (`/query/summary`), and so again every 4 turns, and sends the summary with each question.
  It says who the student is and what they asked, without dates or rules: those come from the passages
  alone. If it fails, the last 6 turns are sent. A summary has a limit a minute of its own, as large as
  that of questions, and counts for the day like a question. The page of `nitt/web/` makes none.
- Answers are cached for `ANSWER_CACHE_TTL_S` (a day), by question, shortened history and summary, day, the
  version of the stored content and the model. Differently worded questions never share an answer.
  An answer that cites nothing is not cached.

### Sharing model keys with the Jobs app

While `LLM_ALT_API_KEYS` is set, `lynx jobs` uses only that key, and `LLM_API_KEYS` is this app's alone: one
`.env` serves both. Without it the Jobs app formats with `LLM_API_KEYS` too, in bulk. A provider often counts
a quota per model, and once a daily one is used up, questions here fail with `llm_quota`. To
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

### Monitoring

Questions, answer times, tokens, updates and errors can be seen on a dashboard: [monitoring](monitoring.md).

## Data

`NITT_DATABASE_URL` puts this app's tables in a database of their own; empty, they are in
`DATABASE_URL`. The free plan's 500 MB do not hold both apps.

- The server keeps accounts, sessions, trackers, jobs and the record of model usage in `DATABASE_URL`: one
  account serves all of Lynx, and trackers belong to accounts.
- The `lynx nitt` commands use `NITT_DATABASE_URL` for everything, their record of model usage included.
- Create or update the tables of each: `lynx db upgrade` works on `DATABASE_URL`, and
  `uv run alembic -x url=<the other URL> upgrade head` on the other. Each gets the tables of both
  apps, and those it does not need stay empty.
- `/api/health` reports it under `databases`, as `nitt`.

| Table | Columns |
| --- | --- |
| `notice` | `id`, `canonical_url` (unique), `title`, `published_at`, `current_hash`, `version_count`, `first_seen_at`, `last_checked_at` |
| `noticeversion` | `id`, `notice_id`, `version_no` (unique per notice), `content_hash`, `raw_snapshot_key`, `text`, `created_at` |
| `sitepage` | `id`, `url` (unique), `title`, `content_type`, `snapshot_key`, `content_hash`, `last_scraped_at` |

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
| `superseded.py` | old files that have a later version, which a crawl leaves out: add to it when an answer quotes one |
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
