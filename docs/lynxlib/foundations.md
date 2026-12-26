# Foundations: core, db, cache, web, telemetry, cli, deps

## Wiring: `lynxlib.deps`

`Settings` combines every block's settings. `Deps` holds what everything needs: `settings`, `db`,
`cache`, `llm`, `clock`. `build_deps(settings)` makes the production ones, opens no connection and
makes no model call. Use it as a context manager in commands; in the server `create_app` closes it.
Without `DATABASE_URL` it raises a `ConfigError`. A server that should start anyway and report it on
`/api/health` passes `database_optional=True`: every use of the database then raises that error.

```python
from lynxlib.deps import Settings, build_deps


async def command() -> None:
    async with build_deps(Settings()) as deps:
        async with deps.db.read() as s:
            ...
```

An app adds settings by subclassing. In a class that combines settings, a class that extends another
must come before it (`ChatSettings` before `LLMSettings`).

```python
from pydantic import Field

from lynxlib.core.config import CsvList
from lynxlib.deps import Settings


class MyAppSettings(Settings):
    myapp_page_size: int = Field(20, ge=1)
    myapp_sections: CsvList = Field(default_factory=list)  # "a, b" in the environment
```

Prefix an app's settings with the app's name: all share one environment. `Deps.settings` is typed as
`Settings`, so an app keeps its own typed reference or a subclass of `Deps`.

## `lynxlib.core`

- `config.BaseConfig`: reads the environment, then the file `LYNX_ENV_FILE` names (default `.env`).
- `errors`: raise a `LynxError` subclass, and the web layer and CLI turn it into the right status
  or exit code. `UsageError` 400, `Unauthorized` 401, `Forbidden` 403, `NotFound` 404, `Conflict`
  409, `ValidationFailed` 422, `TooManyRequests` 429, `ServiceUnavailable` 503, `ConfigError` 503.
  **Its message is shown to users**, so write it for them. Pass `code="..."` for a more exact code.
- `clock`: `SystemClock`, and `FixedClock` for tests (`advance(hours=1)`).
- `timing`: `Stopwatch` times the steps of one piece of work: `with watch.step("fetch"):`, then
  `log.info(..., **watch.fields())` gives `fetch_ms` and `total_ms`.
- `log`: JSON lines on stderr. `with bind(run_id=1):` adds fields to every line inside it. `scrub`
  hides the login inside a URL; logging applies it, storing text in a table does not. It finds no
  other secrets, so never log a key.
- `pacing.RateLimiter(rpm)`: spaces calls to one provider; `await limiter.acquire()`.
- `lanes.Lanes(work, done, parallel=...)`: works on many items at once. Each goes in a named lane with
  a few workers of its own (`lanes.put("slow-host", item, workers=4)`), so a slow kind never holds up
  the rest. Use it in `async with`, and `await lanes.join()` before leaving, which stops the work.
- `repeat.repeat(name, every_s, step, rest_s=...)`: runs a step of a long-running process for ever,
  past its failures. The step returns True to rest longer, such as at a spent quota.

## `lynxlib.db`

```python
from sqlalchemy import select

from lynxlib.db import Database
from lynxlib.registry.models import Site


async def rename(db: Database, slug: str, name: str) -> None:
    async with db.session() as s, s.begin():  # a write: one short transaction
        site = await s.scalar(select(Site).where(Site.slug == slug).with_for_update())
        if site is not None:
            site.name = name


async def names(db: Database) -> list[str]:
    async with db.read() as s:  # a read: autocommit, no BEGIN and COMMIT round trips
        return list(await s.scalars(select(Site.name)))
```

- `db.session()` without `s.begin()` or a commit saves nothing.
- `async with db.exclusive("myapp crawl"):` lets one holder at a time run, across all processes of
  the database. A second one gets `Conflict` ("myapp crawl is already running") at once; it does not
  wait. Use it around a whole writing command, with a name that starts with the app's. It takes one
  pooled connection for the whole block, and a process that dies lets go. If that connection drops
  partway, the lock is gone: the block carries on and only logs `db.lock_lost` when it ends. With
  `Database.for_connection` (tests) the name is held within that object only.
- `await db.at_once(a(), b())` runs independent reads side by side and gives their results in order.
  With a hosted database that saves most of the waiting. Each takes a pooled connection. If one
  fails, the others are stopped. With `Database.for_connection` (tests) they run in turn.
- `await db.background(coro)` starts a write nobody waits for; closing the database waits for it.
- `batch.BatchWriter(save, name=..., size=...)` is for many tasks that each end in a small write: they
  `add` their result, and one task (`run`) saves them in batches, tries a failed one again and halves
  it until only the bad result is left out (`lost`). `close` it, then wait for `run`.
- `batch.given_rows(columns, rows)` passes any number of rows as one parameter, to join or insert.
- A pasted Postgres URL works as is (`normalize_url`). Supabase always gets TLS, and its transaction
  pooler (port 6543) is refused, because it breaks advisory locks: use the session pooler, port 5432.

### Adding tables

1. Map them on `lynxlib.db.Base`, in a `models.py` that only apps and tests import.
2. Import that module in `migrations/env.py` and at the top of `tests/conftest.py`. Without the
   first, Alembic does not see the tables; without the second, the check that migrations match the
   models leaves them out.
3. Write the migration by hand after the newest file in `migrations/versions/`: numbered revision,
   `if_not_exists=True` where a database may have the table, and
   `ALTER TABLE ... ENABLE ROW LEVEL SECURITY` on **every** new table. Without that, Supabase's
   public HTTP API can read it.
4. `alembic` uses `DATABASE_URL`, the real database, unless given `-x url=...`.

**Of the library's tables, only `llm_usage` (0001) and `chunk` + `corpus_version` (0002) have
migrations.** (0003 holds the NITT app's tables.) The tables of accounts, chat, alerts, registry,
scripts, agent and review have models but no migration. The first app that uses a block writes it.
An app's record tables also need `CREATE EXTENSION pg_trgm`
for keyword search, and any SQL function their `tsvector` column uses.

## `lynxlib.cache`

`Cache` is optional Redis. It is fail-open: without `REDIS_URL`, or with Redis down, a read is a miss
and a write is skipped, so callers must always work without it. Rate limits then count in this
process instead of switching off.

```python
from typing import Any

from lynxlib.cache import Cache


async def cached(cache: Cache, question: str) -> Any:
    key = cache.key("myapp", "answer", question)
    if (hit := await cache.get_json(key)) is not None:
        return hit
    value = {"answer": "..."}
    await cache.set_json(key, value, 600)
    return value
```

- `local=True` also keeps a copy in this process. Other processes cannot invalidate it: use it only
  for values that never go wrong, such as an embedding.
- `hit(bucket, ident, limit, window_s)` counts and says whether it is allowed; `used` only looks.
- Two databases must not share one `REDIS_PREFIX`: keys do not say which database they are about.

## `lynxlib.web`

```python
import uvicorn
from fastapi import APIRouter, Depends

from lynxlib.core.errors import NotFound
from lynxlib.deps import Settings, build_deps
from lynxlib.web.app import create_app
from lynxlib.web.guards import DepsDep, require_admin_token

router = APIRouter()


@router.get("/items/{item_id}")
async def item(item_id: int, deps: DepsDep) -> dict[str, int]:
    raise NotFound("no such item")


@router.post("/refresh", dependencies=[Depends(require_admin_token)])
async def refresh() -> dict[str, str]:
    return {"status": "started"}


def main() -> None:
    app = create_app(build_deps(Settings()), mounts=[("myapp", router)])  # /api/myapp/items/1
    uvicorn.run(app, proxy_headers=False, log_config=None)
```

- Always there: `/api/health` (503 when a database is down), `/api/docs`, `/api/openapi.json`.
- An app whose tables are in another database than `deps.db` builds its own `Database` and names it in
  `create_app(..., databases={"myapp": db})`: it is then kept warm, reported by `/api/health` under
  `databases`, and closed with the server. Accounts and model usage stay in `deps.db`.
- Every error has one shape: `{"error": {"code", "message", "details"?}}`. Raise a `LynxError`; do
  not build error responses. Any failed model call shows one fixed sentence (`LLM_UNAVAILABLE` in
  `web/errors.py`).
- `return await event_stream(events())`, from `web.events`, answers with server-sent events; `events`
  is an async generator of `(name, data)`. What fails before the first event is an ordinary error
  with its status; a later failure becomes a last event `error`, with the same `code` and
  `message`. In a page, `for await (const [name, data] of events(path, options))` from
  `/ui/session.js` reads them, and throws at an `error`.
- `require_admin_token` checks the `X-Admin-Token` header against `ADMIN_TOKEN`. While that is empty
  the route answers 403.
- Limit a route with `await enforce(deps, "bucket", client_ip(request, deps), limit, window_s)`, both
  from `web.guards`.
- `APIRouter(route_class=limited_body(max_bytes))`, also from `web.guards`, answers 413 to a larger
  body while it arrives. Without it a route reads a body of any size into memory.
- `replies.versioned_json(request, version, make, max_age_s=30)`: a JSON answer with an ETag, and a 304
  that never calls `make` when the caller has that version. For data that changes as a whole, such as
  a local index: `version` must change whenever the answer could, a new release included. It returns
  a `Response`, so name the shape with `response_model=` for `/api/openapi.json`; it is not checked.
- `pages.Pages(directory)` serves a folder of HTML, scripts and styles with a strict
  Content-Security-Policy: no inline scripts or styles, nothing from other hosts. Mount it with
  `app.mount("/site", Pages(folder))`; `/site/` gives `index.html`, `/site/desk/` gives
  `desk/index.html`. Do not mount it at `/`: it would answer for every unknown path, and API
  paths with a slash too many would get a 404 instead of their redirect. The pages themselves are
  open to everyone, so what is private belongs behind the API.
- `pages.SHARED` is the folder of what the pages of all apps share. Mount it at exactly `/ui`:
  `app.mount("/ui", Pages(SHARED))`. No build step: a page links `/ui/base.css` and its script
  imports from the modules.
  - `base.css`: colours for light and dark, type, buttons, inputs, pills, cards, `.alert`, `.prose`,
    the navigation (`.rail` with `.brand`, `nav` and `.tools`: on the left of a wide screen, on top of
    a small one), side sheets (`dialog.side`) and the sign-in screen (`.welcome`).
  - `dom.js`: `el`, `icon`, `day`, `ago`, `count`, `webUrl` and `markdown(text, cite)`. They put text
    from an API on the page only as text. Never use `innerHTML`.
  - `session.js`: `request(path, options)` calls `/api/<path>` with the person's token;
    `startSession(began, ended)` runs the sign-in form. It needs the elements with the ids it looks
    up (`account-form`, `email`, `password`, `sign-out` and so on), and `/api/auth`. A page that
    needs no sign-in uses `request` alone.
  - `icons.svg` (20 x 20, used through `icon(name)`), `chevron.svg` for selects, `favicon.svg` and the two
    fonts.
- uvicorn needs `proxy_headers=False`, or a caller can choose its own IP address and escape the
  limits, and `log_config=None`, or it replaces the JSON logs. Behind a proxy set
  `TRUST_PROXY_HEADERS=true`.

- `create_app(..., gauges={"myapp.stock": read})` reports sizes to monitoring: see below.
- While monitoring is on, each request to `/api` logs `web.request` with the route's pattern, status and
  time, and what it logs on its way has the same `request_id` and, as `app`, the prefix it is mounted under.

## `lynxlib.telemetry`

How an app tells monitoring what it does. The functions only write log lines, of the same events in every app,
so that one kind of dashboard reads them all. With `LOGFIRE_TOKEN`, `build_deps` starts sending every log
line to Logfire, in the background; an unreachable service holds nothing up. An app never sees Logfire.

```python
from lynxlib.telemetry import report_source, track_run, tracked


@tracked("shop.import")  # run.done, run.failed or run.stopped, with the time and the numbers
async def import_items(limit: int) -> dict[str, int]:
    return {"added": 3, "failed": 0}


def tidy() -> None:
    with track_run("shop.tidy") as run:  # the same for a block of code
        run["removed"] = 2


def read_shop() -> None:
    report_source("acme", ok=True, status="ok", found=40, before=300)  # one of many sources
```

- Name a run or gauge `<app>.<work>`: what is before the dot is sent as `app`. Every line logged inside a
  run carries its `run` and `run_id`.
- `tracked` takes the numbers from what the function returns: a number, a mapping, a dataclass or a model.
  Of a list it sends the length. `quiet=True` is for work that a loop looks for all the time: a run
  whose numbers are all zero is not reported.
- `report_source` marks a source `dropped` when it has less than half of the records of the time before.
- `create_app(..., gauges={"shop.stock": read})` calls `read`, an async function that returns numbers, every
  `TELEMETRY_EVERY_S`. A process without a server runs `measure(gauges, every_s)` as a task.
- **Private by default.** Numbers are sent, but not `..._id`. A text is sent only if its field is
  listed in `telemetry/send.py`; an error becomes its class and an `error_kind`. So log a new field as usual,
  and list it only if a person can never have written what is in it. Never put a person's words into the
  message of a log line, which is sent up to its first colon.
- For tests: `start_telemetry(TelemetrySettings(logfire_token="test"), send_to_logfire=False,
  additional_span_processors=[...])` with Logfire's `TestExporter`, as `tests/lynxlib/test_telemetry.py` does.

What the apps report, the dashboards and the alerts: [monitoring](../monitoring.md).

## `lynxlib.cli`

A package adds commands from outside: a `register(sub)` function, named in `pyproject.toml` under
`[project.entry-points."lynx.commands"]` (then `uv sync` again).

```python
import argparse

from lynxlib.core.errors import ExitCode
from lynxlib.deps import Settings, build_deps


async def _count(args: argparse.Namespace) -> int:
    async with build_deps(Settings()):
        print(args.site)
    return ExitCode.OK


def register(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    count = sub.add_parser("count", help="count the items of a site")
    count.add_argument("site")
    count.set_defaults(handler=_count)
```

Registrars run on every command, so import heavy things inside the handler. A `LynxError` is
printed as `error: ...` and sets the exit code: 1 failure, 2 usage, 3 model calls disabled, 4 needs
review.

- `with safe_errors():` around a handler's work, the opening of `build_deps` included, turns a failed
  model call, database or system error into one such line that quotes no key, URL or SQL. The log
  gets the kind of error. Without it the command ends in a traceback, which can hold all three.
- `add_argument("--limit", type=positive)` takes a whole number above 0.
