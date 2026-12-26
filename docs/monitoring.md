# Monitoring

What NITT and Jobs do can be watched on [Logfire](https://logfire.pydantic.dev): one dashboard for each app,
all logs, and emails when something is wrong. Without a token nothing is sent, and everything works as
before. The code is `lynxlib.telemetry`: see [foundations](lynxlib/foundations.md#lynxlibtelemetry).

## Set it up

1. Sign up at Logfire (the free Personal plan: 10 million records a month, kept for 30 days) and create a
   project, such as `lynx`.
2. In the project's settings, create a write token. Put it in `.env` of the server **and** of the worker:

   ```sh
   LOGFIRE_TOKEN=            # the write token
   TELEMETRY_SERVICE=        # lynx-server or lynx-worker
   TELEMETRY_ENVIRONMENT=    # production, or local on your own computer
   ```

3. Install the package with `uv sync --extra monitoring`. A plain `uv sync` has it through the dev tools,
   and the Docker image has it too. Restart the server and the worker.
4. In Logfire: Dashboards, create a custom one, import JSON. Do it twice, with
   [`monitoring/nitt.json`](monitoring/nitt.json) and [`monitoring/jobs.json`](monitoring/jobs.json).
5. Add the [alerts](#alerts).

`lynx` commands send as well, so a crawl or an ingest from a computer whose `.env` has the token is seen.
To look at the numbers without sending them, read the log: it has the same lines.

## What is sent

Every log line of `lynxlib` and the apps from level INFO, as an event with its fields. The dashboards use:

| Event | When | Fields |
| --- | --- | --- |
| `web.request` | a request to `/api` | app, route pattern, method, status, seconds |
| `retrieval.timing` | a question to NITT | outcome, milliseconds of each step |
| `retrieval.follow_up` | a question asked after others | |
| `llm.usage` | a model call | model, purpose, tokens, cost, seconds, ok |
| `run.done`, `run.failed`, `run.stopped` | a piece of work ended | run, seconds, its numbers |
| `source.read` | a job site was read | source, status, found, before, dropped, problem |
| `gauge.read` | every 5 minutes (`TELEMETRY_EVERY_S`) | gauge, sizes |
| `jobs.searched` | a search for jobs | results, words (yes or no), filters (how many), took_ms |
| `digest.done` | tracker emails went out | sent, empty, failed |

Runs: `nitt.crawl`, `nitt.pages`, `nitt.notices`, `nitt.flush`, `nitt.reembed`; `jobs.scrape`, `jobs.format`,
`jobs.label`, `jobs.claude`, `jobs.index`, `jobs.prune`. The worker looks for work all the time, so those of its
runs that found nothing are not sent.

Gauges: `server.health` (which databases answer), `nitt.content`, `jobs.search` (from the search file, not
the database) and `jobs.backlog` (the worker: texts waiting, database size). They only read.

**Never sent:** questions, answers, what was searched for, emails, names, user ids, IP addresses, keys, the
text of errors, and the name of the computer. A text field leaves only if its name is listed in
`lynxlib/telemetry/send.py`; an error is sent as its class and kind. The one longer text is why a public job
site could not be read, without the query of any address in it. `tests/lynxlib/test_telemetry.py` checks this.
Do not list a field there that can hold what a person wrote.

## Alerts

The free plan allows 10, checked every 10 minutes at the soonest, and mails members of the Logfire
organization only. Create each with Alerts, New alert, Custom query. For Notify choose "when rows first match",
"but not when it recovers". Add those that say "always on" only once the server or the worker runs all day.

### Jobs

No site was read for a day (check every 6 hours, look at 1 day; always on):

```sql
SELECT count(1) AS sites_read FROM records WHERE span_name = 'source.read' HAVING count(1) = 0
```

More than a fifth of the sites fail (every hour, 4 hours):

```sql
SELECT count(1) AS sites, count(1) FILTER (WHERE attributes->>'ok' = 'false') AS failed
FROM records WHERE span_name = 'source.read'
HAVING count(1) >= 50 AND count(1) FILTER (WHERE attributes->>'ok' = 'false') > 0.2 * count(1)
```

Texts wait, and none was formatted for a day (every 6 hours, 1 day):

```sql
SELECT max((attributes->>'waiting_texts')::numeric) AS waiting
FROM records WHERE attributes->>'gauge' = 'jobs.backlog' OR attributes->>'run' = 'jobs.format'
HAVING max((attributes->>'waiting_texts')::numeric) > 0
  AND coalesce(sum((attributes->>'done')::numeric), 0) = 0
```

The search is over an hour behind (every 10 minutes, 30 minutes):

```sql
SELECT min((attributes->>'index_age_s')::numeric) / 60 AS minutes_behind
FROM records WHERE span_name = 'gauge.read' AND attributes->>'gauge' = 'jobs.search'
HAVING min((attributes->>'index_age_s')::numeric) > 3600
```

A database is almost full, NITT's included (every 6 hours, 6 hours):

```sql
SELECT attributes->>'gauge' AS database, max((attributes->>'database_mb')::numeric) AS mb
FROM records WHERE span_name = 'gauge.read' AND (attributes->>'database_mb')::numeric >= 450
GROUP BY 1
```

### NITT

The model key is refused or its credit is used up (every 10 minutes, 10 minutes):

```sql
SELECT span_name, attributes->>'error_kind' AS kind, count(1) AS times
FROM records WHERE attributes->>'app' = 'nitt' AND attributes->>'error_kind' IN ('key', 'quota')
GROUP BY 1, 2
```

The server or a database is down (every 10 minutes, 30 minutes; always on):

```sql
SELECT count(1) AS checks, min((attributes->>'db_nitt')::numeric) AS nitt,
  min((attributes->>'db_main')::numeric) AS main
FROM records WHERE span_name = 'gauge.read' AND attributes->>'gauge' = 'server.health'
HAVING count(1) = 0 OR min((attributes->>'db_nitt')::numeric) = 0
  OR min((attributes->>'db_main')::numeric) = 0
```

An update of the data failed (every 10 minutes, 10 minutes):

```sql
SELECT attributes->>'run' AS work, attributes->>'error' AS error, trace_id
FROM records WHERE span_name = 'run.failed' AND attributes->>'app' = 'nitt'
```

Answers are slow (every 30 minutes, 30 minutes):

```sql
SELECT count(1) AS answers, avg((attributes->>'total_ms')::numeric) / 1000 AS seconds
FROM records WHERE span_name = 'retrieval.timing' AND attributes->>'outcome' = 'answered'
HAVING count(1) >= 3 AND avg((attributes->>'total_ms')::numeric) > 20000
```

Many errors at once, in any app (every 10 minutes, 10 minutes):

```sql
SELECT attributes->>'component' AS component, span_name, count(1) AS times
FROM records WHERE level >= 'error' GROUP BY 1, 2 HAVING count(1) >= 20
```

## Changing the dashboards

Change them in Logfire, export the JSON, and commit it over the file in `docs/monitoring/`, so that the
repository stays the copy to start from. `tests/test_monitoring.py` checks that the events and fields they ask
for are still written somewhere in the code.

## Known limits

- Not yet run against a real Logfire project. The files were checked against the rules of Logfire's own
  editor, and every query against DataFusion, the engine it uses, but nobody has imported them yet.
- The cost of a model call is what the provider reports. OpenRouter does; calls to a provider
  that does not, such as Voyage AI, count as tokens only.
- What a process still had to send when it was killed is lost. One that ends normally sends it.
- No alert says that NITT's notices are no longer updated, as when `lynx nitt worker` is not running. "Last time
  each ran well" on the dashboard shows it.
