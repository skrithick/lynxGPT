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
- `keep_known` names columns in which None means "not known this time": the stored value stays, and
  any other value counts as a change. For what is not read on every scrape, such as a detail page's
  text. Leave them out of `content_hash`, or a record would change each time one is not known.
- `opaque={"text_hash": "text"}`: the log then says `{"text": {"changed": true}}` and no value, for a
  column that means nothing to a reader.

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

### Hundreds of sites in one run

`sync` takes 8 to 12 round trips for each site, one site after another. `records.batch.sync_many`
takes 5 for any number of sites, and comes to the same rows, counts and change log:

```python
from datetime import datetime

from lynxlib.db import Database
from lynxlib.records.batch import SiteRecords, sync_many
from lynxlib.records.record import RecordType, read_records
from lynxlib.records.settings import RecordSettings


async def save_all(
    db: Database, kind: RecordType, scraped: dict[int, list[dict]], now: datetime
) -> None:
    sites = []
    for site_id, raw in scraped.items():
        read = read_records(kind, raw, {"name": "Acme", "slug": "acme", "url": ""}, now)
        sites.append(SiteRecords(site_id, read.rows, complete=read.all_read))
    async with db.session() as s, s.begin():
        done = await sync_many(s, kind, sites, now=now, settings=RecordSettings())
    print(sum(result.added for result in done.values()))
```

- `read_records` only computes. Call it, and judge what it read, before the transaction: `sync_many`
  holds the record table's lock. A large site is best read in a thread.
- `complete=False` is for a partial listing: its records are stored, and none counts as missed.
- `before_write(s, ids)` runs in the transaction just before the rows are written, with only the ids
  that will be: store there what they refer to by foreign key.
- Unlike after `sync`, an unchanged row is not written at all, so `last_seen_at` says when it was last
  written; `updated_at` also moves when a record is removed; the log's `scrape_run_id` is empty; and
  `embed_ids` stays empty, so embed with `backfill_embeddings`.
- It leaves the sites' rows alone: close them with `registry.batch.finish_sites` in the same
  transaction. `db.batch.BatchWriter` collects the results of many sites for it.
- `records.changes` reads the change log with a `RecordType` alone (`recent_changes`,
  `record_changes`), for an app without a `SearchType`.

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

### A local index

`search.local` answers in a few milliseconds from a file beside the server, also while the database is
down. Use it for tens of thousands of records that are searched far more often than they change, when
the database is some way off or too small for search indexes. It adds what SQL search has not: facet
counts, spelling, phrases that set a filter ("size 19 bike leeds"), suggestions, and records that
repeat each other shown as one. It has no search by meaning and no tools for a model; for those, and
for records that must be found the moment they are written, use `SearchType`.

The app gives two things. A `LocalType` says how records are searched: a `FilterSet` in which every
filter has a `local` clause, a `Vocabulary` (`search.words`) with the subject's own words, and which
columns are facets. A `LocalSource` says what the index is made from. `tests/lynxlib/local_example.py`
is a complete, working pair: **copy from it**.

```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request

from lynxlib.deps import Deps
from lynxlib.search.local import LocalIndex, LocalType, search, suggest
from lynxlib.search.local_sync import LocalSource, serve_local


def listings_router(deps: Deps, st: LocalType, source: LocalSource) -> APIRouter:
    index = LocalIndex(Path("data/listings/index.sqlite"), st, deps.clock)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with serve_local(
            index, deps.db, source, deps.clock, every_s=60, max_age=timedelta(days=15)
        ):
            yield

    router = APIRouter(lifespan=lifespan)  # runs inside the server's own when it is mounted

    @router.get("")  # plain functions: FastAPI runs them in threads, as SQLite would block the loop
    def listings(request: Request, q: str = "") -> Any:
        filters = st.filters.from_query(request.query_params.getlist)
        return search(index, q, filters, limit=20)

    @router.get("/suggest")
    def suggestions(q: str = "") -> list[dict[str, str]]:
        return suggest(index, q)

    return router
```

- `FilterDef(name, kind, description, local=...)` takes a function of the value and a `View` that gives
  a set of results: an integer with one bit each. `local.one_of`, `name_contains`, `has_tags`, `since`
  and `at_least` make the usual ones; `view.docs(sql)` runs any statement that gives doc numbers as `d`.
  A clause that returns None limits nothing. The kind "names" is a repeated parameter whose values may
  hold commas, and `read` checks or converts a value, for SQL filters too.
- A `LocalSource` names a table with `id` and `updated_at`. **`updated_at` must move whenever a row
  changes, also when it becomes inactive**: `records.batch.sync_many` does that, `records.sync.sync`
  does not. `fetch` turns rows
  into the file's `records`, `docs` turns records that repeat each other into one `LocalDoc`, and
  `more`, `settle` and `tidy` are for further tables of the app. Raise `version` when what they store
  changes, and the index is rebuilt.
- Rows deleted from the table leave the index within a day. Records with `active=False` stay in it and
  are found with `include_inactive` only. Words that only they hold still count for spelling.
- `sync_local(db, path, st, source, clock)` syncs once, for a command. Several processes can read one
  file, but let one sync it. The file can be deleted at any time, and is then built anew.
- `index.version` changes whenever an answer may: use it for an `ETag`.
- `local.doc_of`, `cards` and `similar` are for the page of one record, inside `with index.use()`.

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
- `Alerts.search` is a `SearchType`, or a `digest.Matcher` that finds the new records elsewhere.
  `alerts.local.LocalMatcher(index)` finds them in a local index, by `LocalDoc.ready`. Matches are
  then the cards, so give `Alerts` a template of your own. If the index is behind, digests fail and
  the next run has the same records, so keep it synced where the digests run.
- `inbox.Inbox(db, clock, sources)`: what is new for a person on the website, and what of it they have read.
  Mail and inbox know nothing of each other: a digest marks nothing as read, and reading changes no digest.
  - A source is `async (user_id, since, until, limit) -> [InboxItem(id, title, at, detail)]`, newest first.
    `at` is when the thing became news, not a date of its own. Items are not stored: the sources are asked each time.
    `inbox.saved_matches(db, LocalMatcher(index), item)` is one: what a person's saved searches with
    `inapp_enabled` find, each from when it was made. `item` makes an `InboxItem` of a card and its time.
  - The routes are ready made. Mount them once, for all apps, with every app's source by name:
    `("notifications", routes.router({"goods": source}))`, `from lynxlib.alerts import routes`. `GET ""` gives
    `{items: [{source, id, title, detail, at, read}], unread, missing}`; `POST /read` takes `{source, id}` and
    `POST /read-all` `{up_to: {source: at}}`, the `at` of the newest item shown, as it came; both give 204.
  - A source that fails is named in `missing`, and the others are shown. The table `inbox_marks` needs a migration.
  - Limits: 30 days, the newest 50 of each source, and an item shows about 10 minutes after it was stored
    (`digest.COMMIT_MARGIN`), so that none can slip in behind what was marked as read. What came before the account
    was made counts as read.
- Mail goes out only with `EMAIL_ENABLED=true`. `FakeMailer` is for tests; `plain_template` is a
  default layout.

## `lynxlib.accounts`

Email and password (scrypt), and opaque bearer tokens of which only the hash is stored.

The routes are ready made: `create_app(deps, mounts=[("auth", accounts_routes.router()), ...])` with
`from lynxlib.accounts import routes as accounts_routes`. Mount them once, for all apps. The `users`
and `sessions` tables need a migration first.

| Route | Does |
| --- | --- |
| `POST /register`, `POST /login` | `{email, password}` → `{token, user}` (201 for register), limited per IP |
| `POST /logout` | 204 |
| `GET /me`, `PATCH /me` | the `user`; `{profile}` replaces the profile |
| `POST /me/password` | `{current_password, new_password}`; 204, and other sessions end |
| `DELETE /me` | `{password}`; 204 |

`user` is `{id, email, profile, is_admin}`. A wrong password also answers 401 on the last two, so a
frontend must not take that for an ended session.

An app guards its own routes like this:

```python
from fastapi import APIRouter, Depends

from lynxlib.accounts.guards import CurrentUser, per_user_limit
from lynxlib.chat import store
from lynxlib.web.guards import DepsDep

router = APIRouter()


@router.get("/chats", dependencies=[Depends(per_user_limit("chats", 60, 60))])
async def chats(user: CurrentUser, deps: DepsDep) -> list[dict]:
    return await store.list_sessions(deps.db, user.id)
```

- Put `limit_auth` on any login or register route of your own. Wrong passwords per account are limited
  inside `Accounts`.
- Without Redis every signed-in request reads the session from the database.
- `require_admin` is for signed-in admins (`User.is_admin`); `web.guards.require_admin_token` is one
  shared secret for operators. They are unrelated.
- `profile` is free JSON for the app. It is sent back to the user, so keep nothing internal in it.
- `AUTH_EMAIL_DOMAINS` allows emails of these domains only, without their subdomains. Others can neither
  sign up nor in (422), and their open sessions no longer count. Nothing is deleted. It checks what was
  typed, not that the address is the person's own.
- There is no email verification and no password reset yet.

## Known limits

- Keyword search needs the `pg_trgm` extension. The embedded test server lacks it, and the tests use a
  stand-in: run them once with `TEST_DATABASE_URL` after changing search SQL.
- A local index needs SQLite 3.43 or later (with FTS5), and about 75 KB of memory for each set it keeps
  at 150,000 results. Its spelling only knows the letters a to z.
- `registry`, `scripts` and `review` tables are needed too, as records belong to a `Site` and a
  `ScrapeRun`.
