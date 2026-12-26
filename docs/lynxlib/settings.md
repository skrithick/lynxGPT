# Settings

Every library setting; an app's own are on the app's page. The names are environment variables, or
lines in `.env` (git-ignored, filled in by hand; `LYNX_ENV_FILE` names another file). Lists are
comma-separated. Durations end in `_S` and are in seconds.

- To answer questions: `DATABASE_URL` and `LLM_API_KEYS`. For scanned PDFs also `FIRECRAWL_API_KEY`.
- `CRAWL_*` is shared by two blocks. `lynxlib.crawl` (whole sites) reads those under "Crawl", the
  agent those under "Agent" and "Scripts".
- Set a default in code only if it is right for every app. What is particular to a deployment belongs
  in `.env`.
- Never open `.env` to see how something is configured: it holds secrets. Ask.

## General

| Variable | Default | |
| --- | --- | --- |
| `LOG_LEVEL` | `INFO` | DEBUG, INFO, WARNING or ERROR |

## Database

| Variable | Default | |
| --- | --- | --- |
| `DATABASE_URL` | empty | Postgres. Needed by nearly everything. Secret |
| `DB_POOL_SIZE` | `5` |  |
| `DB_MAX_OVERFLOW` | `5` | connections beyond the pool |
| `DB_CONNECT_TIMEOUT_S` | `10.0` |  |
| `DB_WARM_CONNECTIONS` | `4` | kept open so that a request does not wait for one |
| `DB_KEEP_WARM_S` | `25.0` | 0 turns it off |

## Cache

| Variable | Default | |
| --- | --- | --- |
| `REDIS_URL` | empty | empty: no Redis. Secret |
| `REDIS_PREFIX` | `lynx` | one per database |
| `REDIS_TIMEOUT_S` | `0.25` |  |
| `REDIS_RETRY_S` | `30.0` | how long Redis is left alone after an error |
| `CACHE_LOCAL_MAX` | `1000` | entries kept in this process |

## Models

| Variable | Default | |
| --- | --- | --- |
| `LLM_API_KEYS` | empty | comma-separated; several are rotated. Secret |
| `LLM_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta/openai/` | any OpenAI-compatible endpoint |
| `LLM_EXTRA_BODY` | `{}` | JSON sent with each call to `LLM_BASE_URL`, for options that only its provider knows |
| `LLM_EMBED_API_KEYS` | empty | Voyage AI keys, comma-separated; needed for anything that embeds. Secret |
| `LLM_EMBED_BASE_URL` | `https://api.voyageai.com/v1/` | Voyage's API, or a stand-in that speaks it |
| `LLM_ENABLED` | `true` | false stops every model call |
| `LLM_MODEL` | `gemini-3.5-flash-lite` |  |
| `LLM_EMBED_MODEL` | `voyage-4-large` | for stored text; changing it means embedding everything again |
| `LLM_EMBED_QUERY_MODEL` | `voyage-4-lite` | for searches; both `voyage-4` models, or the same one |
| `LLM_EMBED_DIM` | `1024` | must be 1024, as the tables are |
| `LLM_EMBED_BATCH` | `128` | texts per request, at most 1000 |
| `LLM_EMBED_CONCURRENCY` | `4` |  |
| `LLM_EMBED_DOCS_PER_MINUTE` | `0` | 0: no pacing |
| `LLM_RPM` | `0` | requests a minute, embeddings not counted; 0: no pacing |
| `LLM_MAX_RETRIES` | `3` | for background calls |
| `LLM_BACKOFF_BASE_S` | `2.0` |  |
| `LLM_BACKOFF_MAX_S` | `60.0` |  |
| `LLM_TIMEOUT_S` | `90.0` |  |
| `LLM_INTERACTIVE_TIMEOUT_S` | `30.0` | when a person waits |
| `LLM_QUERY_EMBED_TIMEOUT_S` | `5.0` |  |
| `LLM_QUERY_EMBED_TTL_S` | `86400` | cache of a search's vector |
| `LLM_KEY_COOLDOWN_S` | `60.0` | rest for a key that failed |
| `LLM_CHARS_PER_TOKEN` | `3.0` | for estimates; low on purpose |
| `LLM_REASONING_EFFORT` | `low` | empty sends nothing |
| `LLM_CHAT_REASONING_EFFORT` | `none` | when a person waits |
| `LLM_BUDGET_CHAT` | `16000` | input tokens per call |
| `LLM_BUDGET_EMBEDDING` | `60000` |  |
| `LLM_BUDGET_AGENT` | `30000` |  |
| `LLM_BUDGET_REVIEW` | `8000` |  |
| `LLM_MAX_OUTPUT_TOKENS` | `4096` |  |
| `LLM_MAX_TOKENS_PARAM` | `max_tokens` | some OpenAI models want `max_completion_tokens` |
| `LLM_TEMPERATURE` | empty | empty: the provider's |
| `LLM_MODELS` | empty | comma-separated, spread over every key; empty: `LLM_MODEL`. Not for `CHAT` calls |
| `LLM_KEY_RPM` | `0` | requests a minute of one key and model; 0: no pacing. `CHAT` calls never wait for it |
| `LLM_KEY_TPM` | `0` | input tokens a minute of one key and model; 0: no pacing |
| `LLM_ALT_API_KEYS` | empty | a second provider's keys, comma-separated; empty: there is none. Secret |
| `LLM_ALT_BASE_URL` | empty | its OpenAI-compatible endpoint; needed with the keys |
| `LLM_ALT_MODELS` | empty | its models, comma-separated; needed with the keys. Not for `CHAT` calls |
| `LLM_ALT_KEY_RPM` | `0` | requests a minute of one of its keys and models; 0: no pacing |
| `LLM_ALT_KEY_TPM` | `0` | input tokens a minute, likewise |
| `LLM_ALT_EXTRA_BODY` | `{}` | JSON sent with each of its calls |
| `LLM_QUOTA_RESET_TZ` | `America/Los_Angeles` | a daily quota starts again at its midnight |

## Web

| Variable | Default | |
| --- | --- | --- |
| `CORS_ORIGINS` | `http://localhost:5173` | comma-separated |
| `GZIP_MIN_BYTES` | `1024` |  |
| `TRUST_PROXY_HEADERS` | `false` | true only behind a proxy you control |
| `ADMIN_TOKEN` | empty | empty: those routes are off. Secret |

## Telemetry

| Variable | Default | |
| --- | --- | --- |
| `LOGFIRE_TOKEN` | empty | A write token. Empty: nothing is sent. Needs the extra `monitoring` |
| `TELEMETRY_SERVICE` | `lynx` | The name of the process, such as `lynx-server` or `lynx-worker` |
| `TELEMETRY_ENVIRONMENT` | empty | Such as `production` or `local` |
| `TELEMETRY_EVERY_S` | `300` | How often sizes and health are read; 0: never |

## Fetch

| Variable | Default | |
| --- | --- | --- |
| `FETCH_DELAY_S` | `1.0` | between requests to one host |
| `FETCH_PER_HOST` | `1` | at once |
| `FETCH_RETRIES` | `3` |  |
| `FETCH_TIMEOUT_S` | `30.0` | one request, those of a crawl too |
| `FETCH_VERIFY_TLS` | `true` | false only for sites with a broken certificate |
| `FETCH_USER_AGENT` | Chrome's | a desktop browser's |

## Documents

| Variable | Default | |
| --- | --- | --- |
| `PDF_MIN_CHARS_PER_PAGE` | `100` | a text layer thinner than this is a scan |
| `HTML_MIN_CHARS` | `200` | less than this needs rendering |
| `FIRECRAWL_API_KEY` | empty | empty: no OCR, no rendering. Secret |
| `FIRECRAWL_MAX_PAGES` | `0` | 0: every page |
| `FIRECRAWL_REQUESTS_PER_MINUTE` | `10` | 0: no pacing |

## Storage

| Variable | Default | |
| --- | --- | --- |
| `STORAGE_ENDPOINT` | empty |  |
| `STORAGE_ACCESS_KEY` | empty | Secret |
| `STORAGE_SECRET_KEY` | empty | Secret |
| `STORAGE_BUCKET` | empty |  |
| `STORAGE_REGION` | `us-east-1` |  |

## Retrieval

| Variable | Default | |
| --- | --- | --- |
| `CHUNK_MAX_TOKENS` | `512` |  |
| `RAG_TOP_K` | `8` | passages per answer |
| `RAG_MAX_DISTANCE` | `0.75` | cosine: 0 same, 2 opposite |
| `RAG_TEMPERATURE` | `0.2` |  |
| `RAG_MAX_OUTPUT_TOKENS` | `1024` |  |
| `ANSWER_CACHE_TTL_S` | `86400` | 0 keeps no answers |

## Crawl (whole sites)

| Variable | Default | |
| --- | --- | --- |
| `CRAWL_MAX_PAGES` | `1000` | 0: no limit |
| `CRAWL_MAX_DEPTH` | `3` | 0: no limit |
| `CRAWL_DELAY_S` | `0.2` |  |
| `CRAWL_CONCURRENCY` | `7` |  |
| `CRAWL_THRESHOLD` | `low` | `high` asks a model about undecided pages |

## Accounts

| Variable | Default | |
| --- | --- | --- |
| `SESSION_TTL_DAYS` | `30` |  |
| `AUTH_EMAIL_DOMAINS` | empty | such as `example.com, example.org`: only these emails sign up or in; empty: any |
| `SCRYPT_N` | `16384` | cost of a password hash |
| `CACHE_AUTH_TTL_S` | `300` |  |
| `RATE_AUTH_PER_IP` | `30` |  |
| `RATE_AUTH_PER_EMAIL` | `10` | wrong passwords |
| `RATE_AUTH_WINDOW_S` | `300` |  |

## Registry

| Variable | Default | |
| --- | --- | --- |
| `SCRAPE_DEFAULT_INTERVAL_H` | `24` |  |
| `SITES_FILE` | `sites.yaml` |  |

## Records

| Variable | Default | |
| --- | --- | --- |
| `SCRAPE_MISSES_TO_REMOVE` | `3` | scrapes without it before a record is inactive |
| `DIFF_TEXT_MAX` | `200` | characters kept in the change log |

## Search

| Variable | Default | |
| --- | --- | --- |
| `CHAT_RESULT_LIMIT` | `8` | records a search tool returns |
| `CHAT_SNIPPET_CHARS` | `240` |  |

## Chat

| Variable | Default | |
| --- | --- | --- |
| `CHAT_MAX_ROUNDS` | `3` | rounds of tool calls per turn |
| `CHAT_HISTORY_BUDGET` | `12000` | tokens of history sent |
| `CACHE_AI_SEARCH_TTL_S` | `600` | for `search_and_pick`; the app passes it |
| `RATE_CHAT_PER_USER` | `20` | for the app's routes, per window |
| `RATE_LLM_WINDOW_S` | `60` | that window |

## Alerts and mail

| Variable | Default | |
| --- | --- | --- |
| `EMAIL_ENABLED` | `false` | false sends nothing |
| `SMTP_HOST` | empty |  |
| `SMTP_PORT` | `587` |  |
| `SMTP_USER` | empty |  |
| `SMTP_PASSWORD` | empty | Secret |
| `SMTP_FROM` | `lynx@localhost` |  |
| `SMTP_STARTTLS` | `true` |  |
| `APP_BASE_URL` | `http://localhost:5173` | for links in mails |
| `DIGEST_HOUR` | `8` | local hour in `DIGEST_TZ` |
| `DIGEST_TZ` | `UTC` | such as Asia/Kolkata |
| `DIGEST_POLL_S` | `60.0` |  |
| `DIGEST_MAX_RECORDS` | `200` |  |
| `SAVED_SEARCHES_MAX` | `50` | per person |

## Scripts

| Variable | Default | |
| --- | --- | --- |
| `SDK_REQUEST_DELAY_S` | `1.0` |  |
| `SDK_PER_HOST` | `1` | requests to one host at once; above 1 they are HTTP/1.1 |
| `SDK_RETRIES` | `3` |  |
| `SDK_TIMEOUT_S` | `30.0` |  |
| `SDK_USER_AGENT` | `LynxBot/1.0 (+crawler; contact: admin@localhost)` | set a real contact |
| `SDK_MAX_PAGES` | `1000` |  |
| `SDK_DETAIL_WORKERS` | `4` |  |
| `SCRAPE_TIMEOUT_S` | `1800.0` | one whole script; the same in every process |
| `SCRAPE_PARALLEL` | `3` | sites at once |
| `SCRAPE_RETRY_DELAY_S` | `30.0` | the same in every process |
| `SCRAPE_DROP_RATIO` | `0.5` | a larger drop than this is not trusted |
| `SCRAPE_MAX_INVALID_RATIO` | `0.2` |  |
| `SCRAPE_UNREACHABLE_STREAK` | `3` | runs before review |
| `CRAWL_VIEWPORT_WIDTH` | `1280` |  |
| `CRAWL_VIEWPORT_HEIGHT` | `900` |  |
| `CRAWL_NAV_TIMEOUT_S` | `30.0` |  |
| `SDK_PRIVATE_HOSTS` | empty | exact names that may be private addresses |

## Agent

| Variable | Default | |
| --- | --- | --- |
| `CRAWL_MAX_STEPS` | `30` | model steps per site |
| `CRAWL_TOKEN_BUDGET` | `400000` | tokens per exploration |
| `CRAWL_MAX_ATTEMPTS` | `3` | scripts the model may write |
| `CRAWL_PARALLEL` | `3` |  |
| `CRAWL_TIMEOUT_S` | `7200` | one whole crawl; the same in every process |
| `CRAWL_STALL_REFUSALS` | `3` |  |
| `CRAWL_THIN_TEXT_CHARS` | `200` |  |
| `CRAWL_FILL_WAIT_S` | `4.0` |  |
| `CRAWL_SAMPLE_RECORDS` | `5` |  |
| `CRAWL_LINK_SAMPLES` | `3` |  |
| `CRAWL_LINK_WAIT_S` | `10.0` |  |
| `CRAWL_STEP_MAX_OUTPUT_TOKENS` | `2048` |  |
| `CRAWL_NETWORK_LIST_CAP` | `4000` | characters |
| `CRAWL_NETWORK_INSPECT_CAP` | `3000` | characters |
| `SCRAPE_TITLE_MIN` | `2` |  |
| `SCRAPE_TITLE_MAX` | `400` |  |
| `SCRAPE_MAX_DUP_RATIO` | `0.1` |  |
| `SCRAPE_DETAIL_FILL_RATIO` | `0.8` | share of records that must have the detail text |
