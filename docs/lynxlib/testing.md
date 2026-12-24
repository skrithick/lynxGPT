# Testing

```sh
uv run pytest tests/lynxlib/test_records.py            # one file
uv run pytest tests/lynxlib -k "agent and not browser" # by name
```

The whole suite (about 2,000 tests) takes many minutes in one process. Run the files you touched, and
several groups of files side by side in separate processes for the rest: each starts a server of its
own.

## What the setup guarantees (`tests/conftest.py`)

- **No setting reaches a test** from your shell or `.env`; model calls are off.
- **No network**: anything but loopback raises `NetworkBlocked`.
- **Never the real database**: a throwaway Postgres is started, or `TEST_DATABASE_URL` is used, which
  is refused if it is the same as `DATABASE_URL`.
- Warnings are errors.

Tests are async without a marker, and share one event loop.

## Fixtures

- `db`: a `Database` in one transaction that is rolled back. Everything shares one connection: code
  that needs two at once (locks, real concurrency) needs its own engine from `db_url`.
- `fresh`: a connection to a new, empty database, for migrations.

## Fakes, all passed in as arguments

| Instead of | Use |
| --- | --- |
| a model | `lynxlib.llm.fake.FakeLLM`, `tool_call` |
| the provider's HTTP API | `tests/lynxlib/fake_openai.py` |
| the clock | `lynxlib.core.clock.FixedClock` |
| Redis | `Cache(fakeredis client)`, or `Cache.disabled()` |
| SMTP | `lynxlib.alerts.mail.FakeMailer` |
| HTTP | `Fetcher(..., transport=httpx.MockTransport(...))`, the same for `AsyncFetcher` and `Converter` |
| the bucket | `FileStore(settings, client=...)` |
| running a script | `ScrapeRuntime(..., executor=...)`, `Crawler(..., executor=...)` |
| waiting | the `sleep=` and `monotonic=` arguments |
| the GitHub repository of `ScriptRepo` | `tests/fake_github.py` |
| a site for scripts or the agent | `tests/lynxlib/script_site.py`, `tests/lynxlib/agent_site.py` |
| a record type | `tests/lynxlib/example.py` (`LISTINGS`, `SEARCH`) |
| a local index | `tests/lynxlib/local_example.py` (`LOCAL`, `ListingSource`, `build`) |

Browser tests are skipped when Chromium is missing (`uv run playwright install chromium`). Say so if you
could not run them.

The embedded Postgres has no `pg_trgm`; `tests/lynxlib/trigram.py` stands in for it. After changing
search SQL, run `test_search.py` once with `TEST_DATABASE_URL` on a server that has it.

`test_boundaries.py` keeps app terms out of the library. `test_docs.py` keeps these pages in step with
the code.
