# Architecture

Status: `lynxlib`, both apps, the account routes and `server.py` are built. [nitt.md](nitt.md)
describes the NITT app, [jobs.md](jobs.md) and [jobs-api.md](jobs-api.md) the Jobs app. The rules are in [guidelines.md](guidelines.md).

## Shape

```text
lynxlib/         building blocks, organised by capability; knows no app
nitt/            answers and notices from institute data
jobs/            job openings, search, trackers, and their web pages
server.py        one FastAPI process that mounts the apps
frontend/        the pages as a React app of its own; it knows the backend only through /api
migrations/      one history for all tables
tests/lynxlib/   tests/nitt/   tests/jobs/
docs/
```

Dependencies point one way: `server.py` → apps → `lynxlib`. The apps do not know each other. A new app
is a new folder with its tables, routes and commands, and one line in `server.py`.

Alternatives that were turned down: building on the Jobs package (the library would stay shaped by
jobs), and a wrapper over both old codebases (keeps all duplication).

## One server, separate routes

All apps are served on one port. Each has its own prefix:

| Prefix | Owner |
| --- | --- |
| `/api/health`, `/api/docs`, `/api/openapi.json` | `lynxlib.web` |
| `/api/auth` | accounts, shared by all apps |
| `/api/nitt` | the NITT app |
| `/api/jobs` | the Jobs app |
| `/jobs/`, `/jobs/admin/` | its pages, from `jobs/web/` |
| `/nitt/` | the NITT app's page, from `nitt/web/` |
| `/ui/` | what all pages share, from `lynxlib/web/ui/` |
| `/` | leads to `/jobs/` |

`server.py` is:

```python
from pathlib import Path

import uvicorn
from fastapi.responses import RedirectResponse

from jobs.app import Jobs
from jobs.routes import router as jobs_router
from lynxlib.accounts.routes import router as accounts_router
from lynxlib.deps import Settings, build_deps
from lynxlib.web.app import create_app
from lynxlib.web.pages import SHARED, Pages
from nitt.app import build_nitt
from nitt.routes import router as nitt_router

# Without a database it still starts, so that /api/health can say what is missing.
deps = build_deps(Settings(auth_email_domains=["nitt.edu"]), database_optional=True)
nitt = build_nitt(deps)  # accounts and jobs are in the database of `deps`
app = create_app(
    deps,
    mounts=[
        ("auth", accounts_router()),
        ("nitt", nitt_router(nitt)),
        ("jobs", jobs_router(Jobs(deps))),
    ],
    databases={} if nitt.deps.db is deps.db else {"nitt": nitt.deps.db},
)
HERE = Path(__file__).parent
app.mount("/ui", Pages(SHARED))
app.mount("/jobs", Pages(HERE / "jobs" / "web"))
app.mount("/nitt", Pages(HERE / "nitt" / "web"))


@app.get("/", include_in_schema=False)
def home() -> RedirectResponse:
    return RedirectResponse("/jobs/")


if __name__ == "__main__":
    # Both off: see `lynxlib.web` in docs/lynxlib/foundations.md.
    uvicorn.run(app, host="127.0.0.1", port=8000, proxy_headers=False, log_config=None)
```

It only puts things together: no routes but the way from `/` to the first page, no logic. Importing it connects to nothing, and must stay
so.

Another app goes beside these: it shares `deps` and adds one entry to `mounts`. The account routes
serve every app, so they are the library's (`lynxlib.accounts.routes`). So are those of the website's
notifications (`lynxlib.alerts.routes`): `server.py` hands them each app's news, `nitt/inbox.py` and
`jobs/trackers.py`, as the apps may not import each other. Only `@nitt.edu` emails have an
account: `server.py` says so, not `.env`, so that no machine can forget it. NITT's routes ask for no login.
Its tables may be in a database of their own ([nitt](nitt.md#data)).

## Inside an app

```text
<app>/models.py       tables
<app>/settings.py     settings, prefixed with the app's name
<app>/...             rules, parsing, prompts, record types
<app>/operations.py   every operation as a plain async function
<app>/routes.py       a router: check the caller, call an operation, return its result
<app>/cli.py          commands: parse arguments, call the same operation
```

Routes and commands hold no logic. So a command, a route, a scheduler or a later dashboard can all do the
same thing in the same way.

`nitt/` is the example to follow. Its operations take one object (`Nitt`) that holds what they
need, and its settings are a `BaseConfig` of their own.

The bucket and the vector store are shared by all apps, so an app added later must start its
stored files' names and its `Chunk.source` values with its own name. The prefixes `notices/`,
`pages/` and `converted/` and the sources `notices` and `site_pages` are NITT's.

A new app must also be added to:

- `pyproject.toml`: the wheel's `packages`, ruff's `src` and `known-first-party`, mypy's `files`,
  and its commands in the `lynx.commands` entry points (then `uv sync`).
- `migrations/env.py` and `tests/conftest.py`: an import of its `models`.

## Shared conventions

- **Errors:** `{"error": {"code", "message", "details"?}}`, for every route.
- **Users:** `Authorization: Bearer <token>`. **Operators:** `X-Admin-Token`; while `ADMIN_TOKEN` is
  empty, those routes are off and only the commands work.
- **Streams:** server-sent events, `event: <type>` and `data: <json>`.
- Request and response bodies are typed, so that `/api/openapi.json` describes the whole API for a
  frontend.

## Deliberately left out

| Not built | How it can be added |
| --- | --- |
| NITT admin dashboard | operations are plain functions; model usage is recorded in `llm_usage` |
| Jobs assistant (chat, AI search) | `chat` exists; left out by the owner's decision |
| NITT logins, stored chats | `accounts` and `chat` exist |
| NITT email alerts | new notices are in the website's notifications only; ingestion reports what is new or changed |

Both apps have pages, and the Jobs app an admin page and Docker files, because the owner asked for
them. A page of an app may link to the other app's, but loads files only from its own folder and
`/ui/`.

No stubs for the above. They are listed so that nobody builds against them, or makes them harder.
