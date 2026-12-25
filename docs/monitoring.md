# Monitoring: New Relic

What the apps send, the dashboard, the alerts, and what each kind of failure usually means. How the
code sends it is `lynxlib.telemetry` in [foundations](lynxlib/foundations.md).

## Setting it up

1. A New Relic account (the free tier is enough: 100 GB a month, at least 8 days of data). Use a
   shared team address, so that it does not depend on one person.
2. Its ingest licence key (profile menu, API keys, type INGEST - LICENSE) goes in `.env` as
   `NEW_RELIC_LICENSE_KEY`, with a `NEW_RELIC_APP_NAME` per process kind. Never in git or a chat.
3. Locally: `uv sync --extra telemetry`. The Docker image has the agent already.

Without the key nothing is sent, and nothing else changes.

## What is sent

| Event | From | One per |
| --- | --- | --- |
| `AppError` | every app, by `build_deps` | error line, or failure logged as a warning |
| `LLMCall` | every app, by `build_deps` | model call |
| `ScrapeRun` | the Jobs app ([jobs](jobs.md), "Monitoring") | board and run |
| `IngestRun` | the NITT app ([nitt](nitt.md), "Monitoring") | ingest run |

## Dashboard

`docs/monitoring-dashboard.json` has three pages: errors and debugging (errors by kind, service and
board, the latest errors), scraping (jobs scraped, success rate, failed and slow sites, database
errors during runs, NITT ingest runs) and model usage (calls, tokens, refusals, errors by model).

To import it, put the account's number in place of each `0` under `accountIds` (the file spreads
it over several lines, so a one-line search and replace misses it), then paste the result under
Dashboards, Import dashboard:

```sh
uv run python - 1234567 <<'END'
import json, sys
d = json.load(open("docs/monitoring-dashboard.json"))
for page in d["pages"]:
    for widget in page["widgets"]:
        for query in widget["rawConfiguration"].get("nrqlQueries", []):
            query["accountIds"] = [int(sys.argv[1])]
json.dump(d, open("/tmp/dashboard.json", "w"), indent=2)
END
```

`/tmp/dashboard.json` is the file to paste; it stays out of the repository.

## Alerts

All in one policy, with one workflow that sends email to the team address. Alerts, Alert
conditions, New alert condition, Write your own query; streaming method Event timer.

| Name | Query | Window | Critical when |
| --- | --- | --- | --- |
| LLM key or quota | `SELECT count(*) FROM AppError WHERE error_type IN ('auth_failed', 'quota_exceeded')` | 1 min | above 0, at least once in 5 min |
| Many sites failing | `SELECT percentage(count(*), WHERE status != 'ok') FROM ScrapeRun` | 30 min | above 20, at least once in 30 min |
| Database errors | `SELECT count(*) FROM AppError WHERE error_type = 'db_error'` | 10 min | above 5, at least once in 10 min |

Not added yet: one for no `ScrapeRun` in 7 hours (loss of signal). It would fire until the worker
runs on a server. Close an issue after a test: while it is open, new failures join it and no new
email goes out. The thresholds are first guesses; set them after a few real runs.

## What a kind usually means

| `error_type` | Usually | First thing to check |
| --- | --- | --- |
| `rate_limited` | asked too fast (429) | the pace of that host or key |
| `quota_exceeded` | a daily or billing quota is spent | the key's quota; more keys or models |
| `auth_failed` | a key is wrong or expired | the key in `.env` |
| `timeout` | a slow site or a script over its limit | the site; the time limits |
| `network` | could not connect | the server's network; the site may be down |
| `upstream_error` | the other side broke (5xx) | usually passes; look again later |
| `blocked` | a site refused us (401, 403, bot protection) | nothing to work around; leave it |
| `not_found` | the page is gone (404) | the board's address |
| `site_changed` | the page loaded, nothing found where it used to be | `lynx jobs scrape --board SLUG` |
| `bad_output` | a model or parser returned something unusable | the prompt, the model |
| `db_error` | Postgres: a dropped connection, a failed statement | the database and its connections |
| `cache_down` | Redis unreachable | Redis; everything works without it |
| `storage_error` | the bucket | its keys and name |
| `unknown` | anything else, probably a bug | the log line's trace |

## Limits

Not tried against a real account from this code yet. The agent also forwards log messages, not
their fields: the fields reach New Relic only through `AppError`, masked as in the log.
