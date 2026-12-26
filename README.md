# LynxGPT

A platform for students of NIT Trichy. It has a shared library, `lynxlib`, and two apps on it. The
NITT app collects the institute's notices and site pages and answers questions from them. The
[Jobs app](docs/jobs.md) collects job openings in India, and has web pages for searching them.

The website for both is the React app in [frontend/](frontend/README.md), with one sign-in. What changed last,
and how to connect both databases, is in [handoff.md](handoff.md).

## Setup

You need [uv](https://docs.astral.sh/uv/) and nothing else: it installs Python 3.12 and the
packages. To run the app you also need a Postgres with pgvector 0.8 or newer (such as Supabase),
an S3-compatible bucket and a model API key. Windows and Linux use the same commands.

```sh
uv sync
```

## Settings

Make a file `.env` in the repository's root, one `NAME=value` per line. It is git-ignored: keep
secrets there and nowhere else. Environment variables work too. Every library setting and its
default is in [settings](docs/lynxlib/settings.md); the apps' own are on their pages:
`NITT_*` in [nitt](docs/nitt.md), `JOBS_*` in [jobs](docs/jobs.md).

| Needed for | Settings |
| --- | --- |
| everything | `DATABASE_URL` |
| NITT in a database of its own, beside Jobs and the accounts | `NITT_DATABASE_URL` ([more](docs/nitt.md#data)) |
| answering questions | `LLM_API_KEYS` |
| ingesting | `LLM_API_KEYS`, `STORAGE_ENDPOINT`, `STORAGE_ACCESS_KEY`, `STORAGE_SECRET_KEY`, `STORAGE_BUCKET` |
| the crawl, ingest and flush routes, the Jobs admin page | `ADMIN_TOKEN` (empty: they are off) |

Optional:

- `FIRECRAWL_API_KEY`: reads scanned PDFs and pages built by JavaScript. Without it they are stored
  with what text they have, and converted by a later run that has a key.
- `STORAGE_REGION` (default `us-east-1`), `REDIS_URL` and `REDIS_PREFIX` (shared cache),
  `CORS_ORIGINS`, `NITT_SITEMAP_PATH` (default `data/sitemap.json`), `LLM_BASE_URL`, `LLM_MODEL`.

On Supabase use the session pooler's URL (port 5432). If fetching fails on the site's TLS
certificate, `FETCH_VERIFY_TLS=false` turns the check off.

## Database

```sh
uv run lynx db upgrade
```

This writes to `DATABASE_URL`. Use a new, empty database: nothing is carried over
from the earlier backend (geese).

## Run the server

```sh
uv run python server.py
```

It listens on `127.0.0.1:8000`. API docs are at `/api/docs`, health at `/api/health`, the apps
under `/api/nitt` and `/api/jobs`, accounts under `/api/auth`, and the pages at `/jobs/` and
`/nitt/`. For another address:

```sh
uv run uvicorn server:app --no-proxy-headers --host 0.0.0.0 --port 8000
```

Keep `--no-proxy-headers`: without it uvicorn takes a local caller's address from the
`X-Forwarded-For` header, so a caller can pick its own. Behind a proxy of yours, keep it and
also set `TRUST_PROXY_HEADERS=true`. Questions are
limited per address and per day: see [limits](docs/nitt.md#limits-on-questions).

With Docker: `docker compose up -d --build`, see [running it on a server](docs/jobs.md#running-it-on-a-server).

## Update the data

These write to the database, and most cost model or OCR credits.

```sh
uv run lynx nitt crawl --max-pages 20         # a small first run: 20 pages, no notices
uv run lynx nitt ingest-site --max-pages 20
uv run lynx nitt refresh                      # everything: crawl, pages, then notices
uv run lynx nitt --help                       # ingest-notices, flush, reembed and the options
```

Notices have no limit, also not with `--max-pages`. The first `ingest-notices` or `refresh`
processes every notice on the list, which costs model and OCR credits.

In schedules, run `ingest-notices` on its own and often, beside a daily or weekly `refresh`: in
`refresh` the notices come last, so one failed step before them means none that day.

For jobs: `uv run lynx jobs worker` keeps them up to date; [its commands](docs/jobs.md#commands).

Run the NITT commands from the repository's root, on the machine of the server: the crawl keeps its list of pages
in a local file. Options, exit codes and what stops a run are in [the app's page](docs/nitt.md).

## Checks

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

Tests use no real service. The whole suite takes many minutes; browser tests are skipped without
Chromium (`uv run playwright install chromium`). See [testing](docs/lynxlib/testing.md).

## Docs

- [The NITT app](docs/nitt.md): routes, errors, commands, limits
- [Architecture](docs/architecture.md): how the apps and the server fit together
- [Guidelines](docs/guidelines.md): binding rules for writing code here
- [The Jobs app](docs/jobs.md): commands, how it works, running it on a server; its
  [routes](docs/jobs-api.md) and the [design of its pages](docs/jobs-design.md)
- `docs/lynxlib/`: one page per part of the library; [AGENTS.md](AGENTS.md) says which
