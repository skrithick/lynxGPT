# Records and people: records, search, chat, alerts, accounts

`tests/lynxlib/example.py` is a complete, working record type (table, change log, `normalize`,
filters, `SearchType`). **Copy from it** when an app defines its own.

## `lynxlib.records`

The app defines two tables and one `RecordType`; the library does the rest.

- The table takes `RecordMixin` (id, site, `is_active`, seen dates, hashes, vector) and adds its own
  columns. The change log takes `ChangeMixin` and names the table in `__record_table__`. Index
  `(site_id, is_active)`.
- `normalize(raw, defaults, now)` turns one scraped dict into column values: always the same columns,
  with `id`, `content_hash` and `extra` among them. It raises `InvalidRecord("reason_code")` for a bad
  record. Returning the wrong columns is a bug and raises `RecordTypeError`.
- `id` comes from `record_id(url, *fallback)`: ids are global, so one URL listed by two sites is one
  row.
- `content_fields` are compared and logged. `fill_once` are written only while empty, for values that
  drift, such as "posted 3 days ago". `in_scope` returns a reason to leave a record out.

`sync` applies one complete scrape of a site in one transaction:

```python
from datetime import datetime

from lynxlib.db import Database
from lynxlib.records.record import RecordType
from lynxlib.records.settings import RecordSettings
from lynxlib.records.sync import sync


async def save(
    db: Database, kind: RecordType, site_id: int, raw: list[dict], now: datetime
) -> None:
    done = await sync(db, kind, site_id, raw, now=now, settings=RecordSettings())
    print(done.added, done.updated, done.removed, done.invalid_reasons)
```

- Pass **everything** the site lists. A stored row that is not in the list counts as missed, and after
  `SCRAPE_MISSES_TO_REMOVE` misses in a row it is marked inactive, never deleted.
- If any record could not be read, nothing counts as missed in that sync.
- Normally you do not call `sync`: `ScrapeRuntime` does, after judging the result
  ([scraping](scraping.md)).
- Embedding is separate and optional: `embed_records(db, llm, kind, done.embed_ids)` after the
  commit, or `backfill_embeddings(db, llm, kind)` for all that lack a current vector. A
  failed model call is logged, not raised.

## `lynxlib.search`

A `FilterSet` defines each filter once, and from it come the model's tool parameters, the query string
parsing and the SQL. A `SearchType` names the columns that search uses; it checks them when made.

```python
from collections.abc import Callable
from typing import Any

from lynxlib.db import Database
from lynxlib.search.queries import SearchType, keyword_search


async def results(
    db: Database, st: SearchType, q: str, getlist: Callable[[str], list[str]]
) -> list[dict[str, Any]]:
    filters = st.filters.from_query(getlist)  # `request.query_params.getlist`
    page = await keyword_search(db, st, q, filters, limit=20, snippet_chars=200)
    return page.items  # `page.total` is 0 on a page past the last
```

- Always `parse` (or `from_query`) filters before `where` or a search. Unknown names are ignored there;
  a saved search refuses them (`alerts.saved.parse_filters`), since ignoring one would widen it.
- An empty query lists the newest. Active records only, unless `include_inactive`.
- `semantic_search` needs embedded rows, and raises `SemanticUnavailable` when it cannot work: fall back
  to keyword search.
- `get_record` gives one row with its latest changes; `recent_changes` is the feed over all.
- `search_tools(st, settings, noun="listing", ...)` offers the same to a model. `forced_filters`
  binds both searches whatever the model asks for, but `get_<noun>` and `recent_changes` still reach
  every record: it is a preference, not access control.

## `lynxlib.chat`

`Assistant` answers in a stored session, calling tools for a few rounds, and saves as it goes.

```python
import json
import uuid
from collections.abc import AsyncIterator

from lynxlib.chat import store
from lynxlib.chat.assistant import Assistant
from lynxlib.db import Database


async def events(assistant: Assistant, session_id: uuid.UUID, text: str) -> AsyncIterator[str]:
    async for event in assistant.run(session_id, text):
        yield f"event: {event.type}\ndata: {json.dumps(event.data, default=str)}\n\n"


async def start(
    db: Database, assistant: Assistant, user_id: int, session_id: uuid.UUID, text: str
) -> AsyncIterator[str]:
    await store.require_session(db, user_id, session_id)  # NotFound unless it is theirs
    return events(assistant, session_id, text)
```

- **`run`, `list_messages` and `recent_messages` do not check the owner.** Call `require_session` first.
- Events: `token`, `tool_call`, `tool_result`, then `done` or `error`. Error events already hold text
  fit for users.
- A reader who leaves early leaves a "partial" reply in the history. Two turns of one session wait
  for each other, but only within one server process.
- `search_and_pick` (`chat.tools`) is the version without a conversation: one model call writes the
  searches, a second picks results and says why. It is cached.
- `retrieval.Answerer` stores nothing and does not stream; `Assistant` does both, but needs accounts.

## `lynxlib.alerts`

- `saved`: a person's saved searches (`create_saved`, `list_saved`, `update_saved`, `delete_saved`).
- `digest.send_digests(alerts)`: one mail each with what is new since their last one. `dry_run=True`
  sends nothing and moves no window. A failed mail is retried with the same records on the next run,
  and two runs at once do not send twice.
- `schedule.run_loop(alerts)`: the long-running process that does it daily at `DIGEST_HOUR` in
  `DIGEST_TZ`.
- Mail goes out only with `EMAIL_ENABLED=true`. `FakeMailer` is for tests; `plain_template` is a
  default layout.

## `lynxlib.accounts`

Email and password (scrypt), and opaque bearer tokens of which only the hash is stored.

```python
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from lynxlib.accounts.guards import AccountsDep, CurrentUser, limit_auth, per_user_limit
from lynxlib.chat import store
from lynxlib.web.guards import DepsDep

router = APIRouter()


class Credentials(BaseModel):
    email: str
    password: str


@router.post("/login", dependencies=[Depends(limit_auth)])
async def login(body: Credentials, accounts: AccountsDep) -> dict[str, str]:
    token, _user = await accounts.login(body.email, body.password)
    return {"token": token}


@router.get("/chats", dependencies=[Depends(per_user_limit("chats", 60, 60))])
async def chats(user: CurrentUser, deps: DepsDep) -> list[dict]:
    return await store.list_sessions(deps.db, user.id)
```

- Put `limit_auth` on login and register. Wrong passwords per account are limited inside `Accounts`.
- `require_admin` is for signed-in admins (`User.is_admin`); `web.guards.require_admin_token` is one
  shared secret for operators. They are unrelated.
- `profile` is free JSON for the app. It is sent back to the user, so keep nothing internal in it.
- There is no email verification and no password reset yet.

## Known limits

- Keyword search needs the `pg_trgm` extension. The embedded test server lacks it, and the tests use a
  stand-in: run them once with `TEST_DATABASE_URL` after changing search SQL.
- `registry`, `scripts` and `review` tables are needed too, as records belong to a `Site` and a
  `ScrapeRun`.
