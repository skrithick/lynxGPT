# Architecture

Status: `lynxlib` is built. `server.py` serves the open routes of the NITT app; the rest is
planned. `docs/nitt.md` has the plan of the NITT app and `docs/jobs-api.md` the routes of the Jobs app.
The rules are in `docs/guidelines.md`.

## Shape

```text
lynxlib/         building blocks, organised by capability; knows no app
nitt/            answers and notices from institute data
jobs/            job openings, alerts and assistant
server.py        one FastAPI process that mounts the apps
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

```python
import uvicorn

from lynxlib.deps import Settings, build_deps
from lynxlib.web.app import create_app

deps = build_deps(Settings(), database_optional=True)  # starts, and /api/health says it is down
app = create_app(deps, mounts=[])  # ("auth", ...), ("nitt", ...), ("jobs", ...)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, proxy_headers=False, log_config=None)
```

`server.py` only puts things together: no routes, no logic. Whoever builds the first app creates it, and
the next one adds a line. Importing it must not connect to
anything.

The account routes serve every app, so they are not part of one. They belong beside
`lynxlib.accounts`, as a router that `server.py` mounts under `auth`. NITT itself has no logins for now.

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

When the first app is added, `pyproject.toml` must list its folder in the wheel's `packages`, in ruff's
`src` and `known-first-party`, and in mypy's `files`, along with `server.py`; its commands go in the
`lynx.commands` entry points.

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
| Frontend | from the OpenAPI schema; `CORS_ORIGINS` exists |
| Admin dashboard | operations are plain functions; model usage is recorded in `llm_usage` |
| Docker | all settings come from the environment, and there is one entry point |
| NITT logins, stored chats | `accounts` and `chat` exist |
| NITT email alerts | ingestion reports what is new or changed |
| NITT rate limits | `enforce` from `lynxlib.web.guards` |

No stubs for these. They are listed so that nobody builds against them, or makes them harder.
