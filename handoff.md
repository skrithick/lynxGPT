# Handoff: the React app, the Jobs app, the shared pages and the NITT page

State on 2026-12-26. It covers everything that the branch `jobs-app` added to `main`, and the fix after it. How things
work is in `docs/`; this file says what changed, why, and what is still open.

## Newest: new notices by themselves (2026-12-27)

- **`uv run lynx nitt worker`** looks for new notices every two hours: [how](docs/nitt.md#schedules). It runs on
  someone's computer until Lynx is on a server, where it becomes a service of its own.
- The `lynx nitt` commands now use `NITT_DATABASE_URL` alone, where it is set. Before, they wrote their token
  counts to `DATABASE_URL`, which holds jobs and accounts.

## Before that: monitoring for both apps (2026-12-26, night)

- **NITT and Jobs can be watched on Logfire**, once its token is in `.env`: [set-up](docs/monitoring.md). Without
  it nothing is sent and nothing changes.
- The shared part is the new block `lynxlib.telemetry`. In the Jobs app only reporting was added: a line for each
  site read (`pipeline.py`), decorators on the long-running functions, a line for each search, and two functions
  that read sizes (`operations.py`). What it reads, writes and answers is as before, and there is no
  migration.
- Still open: importing the dashboards and creating the alerts, which needs the Logfire account.

## Before that: one website, one sign-in, two databases (2026-12-26, evening)

**In short:** `frontend/` is the new website for NITT and Jobs. It talks to the real backend, and one
account opens both. NITT works on its real data. Jobs works too, but needs its own database connected:
[how to](#connect-the-jobs-database).

### What changed

- **`frontend/` (React)** has its own design now, close to T3 Chat and T3 Code; only the dark teal and Space
  Grotesk are as before. The design is in `docs/jobs-design.md`, how to run and host it in `frontend/README.md`.
- **One sign-in for all of Lynx.** `/jobs/` and `/nitt/` lead to `/sign-in/` without a session, and back to
  the address asked for afterwards. Signing out ends it in every tab. `/jobs/admin/` keeps its own token.
- **Two databases, one server.** A free Supabase project (500 MB) does not hold both apps. The new
  setting `NITT_DATABASE_URL` gives NITT its own:

  | Setting | Holds |
  | --- | --- |
  | `DATABASE_URL` | jobs, accounts, sessions, trackers, the record of model usage |
  | `NITT_DATABASE_URL` | notices, site pages, and their chunks and vectors |

  Accounts are beside the jobs because trackers belong to accounts. Left empty, `NITT_DATABASE_URL` changes
  nothing: a setup that only runs Jobs needs no edit.
- **`lynxlib`**: `create_app(..., databases={name: db})` keeps further databases warm, reports them in
  `/api/health` and closes them. Without it the server is as before.
- **The React Jobs page follows the present API**: one "Location", "Posted 30+ days ago", and no "Openings".
  When a field or filter of `/api/jobs` changes, change `frontend/src/lib/types.ts`, `frontend/src/jobs/` and
  `frontend/mock/jobs.ts` in the same commit: nothing else notices that they no longer agree.
- The routes, tables and Python code of the Jobs app were not touched, and that step had no migration.

- **Notifications**: the React app has a bell for new notices and for new jobs that a tracker matches, with what is
  unread. It is apart from the mail of trackers ([routes](docs/jobs-api.md#notifications)). It needs migration 0010,
  which adds the table `inbox_marks` to the database of the accounts. The pages in `jobs/web/` and `nitt/web/` have no bell.
  A tracker's "Email me" stops the mail only now, where it used to pause the tracker.
- **Only `@nitt.edu` emails have an account** (`server.py`). Older accounts with another email stay in the
  database, but cannot sign in. Whether the address is the person's own is not checked yet.

### Connect the Jobs database

Whoever has the Jobs database sends its URL privately, never through git or an issue. Then, in `.env` on the
machine that runs the server:

1. If `DATABASE_URL` is the NITT database, rename that line to `NITT_DATABASE_URL`.
2. Set `DATABASE_URL` to the Jobs database (Supabase: the session pooler, port 5432).
3. It must be at migration 0010. `uv run alembic current` shows where it is, and `uv run lynx db upgrade`
   updates it. That writes to the shared database, so agree on it first, and read what is said about 0008 below.
   The NITT database is at 0007 and needs none of 0008 to 0010.
4. Restart the server. `/api/health` should say `"db": "ok"` and `"databases": {"nitt": "ok"}`. The list of
   jobs is empty until the search index has been built.

To know before starting:

- Accounts made while `DATABASE_URL` was the NITT database stay there: those people sign up again.
- `lynx nitt ...` uses `NITT_DATABASE_URL` where it is set, `lynx jobs ...` always `DATABASE_URL`.
- **Model settings are shared.** NITT answers with `LLM_MODEL` (now DeepSeek through OpenRouter, held to
  chosen hosts by `LLM_EXTRA_BODY`), which costs money. `lynx jobs` formats with the NVIDIA key
  (`LLM_ALT_API_KEYS`) and leaves the paid one alone, so one `.env` serves both. Without an NVIDIA key it formats on the paid one.
  The server itself formats nothing.
- NITT also needs `LLM_EMBED_API_KEYS` (Voyage AI) to search for a question.

### Run it

```sh
uv sync
uv run python server.py             # the backend, on port 8000

cd frontend                         # in a second terminal
npm ci
npm run dev                         # the website: http://localhost:5173
```

`npm run mock` shows the website with made-up data, without a backend. Only one of `dev` and `mock` runs at a time.

### Tested, and not

- The real `server.py` ran on two throwaway databases with sample data and a stand-in for the model, and was
  used through the website: accounts, sessions that end, questions, notices, search, filters, trackers, admin.
- On the real NITT database: the server starts and serves the 118 notices. No account was made and no
  question asked there through the new website.
- Not yet: the website on the real Jobs database, on a server, on a real phone, or in Safari and Firefox.

### Open

- **The NITT routes are open to anyone who knows the address**; only the website asks for a sign-in. Agreed
  for a small trial, with the limits on questions as the brake. Look at it again before a public launch.
- The older pages (`jobs/web/`, `nitt/web/`, `lynxlib/web/ui/`) still run on port 8000. `server.py` does not serve the
  React app: hosting it is in `frontend/README.md`. Whether the older ones go is for the owners to decide.
- Each question uses up to three database connections at once: test the load before a wide launch.
- Tracker emails need the mail settings, and `REDIS_URL` is not set.

## Read this first

1. **Merged into `main`, and nothing runs on a server yet.** Everything works on a developer's machine only.
2. **Migration 0004 is new** (12 tables). `uv run lynx db upgrade` applies it. It touches no NITT table.
   **0005** adds 13 columns to `job_texts` for the filters below. **0006** adds two for the
   key points. **0007** widens the vectors for Voyage AI, and changes nothing the Jobs app uses. **0008** adds
   `job_labels` and three columns, and turns `jobs.posted_at` into `posted_text`: it rewrites that table, so
   run it on an emptied or small one. All must be applied before this code runs.
   **0009** drops two columns of `job_texts` that 0008 added and nothing reads any more. Take 0010 for the next one.
3. **`uv sync` is needed:** one new dependency, `tldextract`. The Jobs app also needs
   `uv run playwright install chromium`.
4. **Run one worker only, anywhere.** `lynx jobs worker` starts on all 2,031 boards, on all formatting and
   on every queued Claude request. It has no small mode. A developer's machine and a server that share
   one database must not both run it.
5. **NITT has a page, at `/nitt/`,** and its data since 2026-12-26, in a database of its own: 118 notices and 2,776
   site pages. Loading it again (`crawl`, `ingest-site`, `ingest-notices`) costs embedding and OCR credits.
6. **`lynxlib` grew a lot.** Existing calls keep working, but a few things behave differently:
   see [what the NITT app may notice](#what-the-nitt-app-may-notice).
7. **Never tried for real:** the Docker image, ARM64, a scraper request through GitHub, tracker emails,
   the website on the real Jobs database.
8. **Money and quotas:** formatting uses an NVIDIA key on its free tier (`LLM_ALT_*`), which is for testing only. Claude's scrapers use the plan of
   whoever owns the cloud task. Supabase's free plan ends at 500 MB, and a full load is expected to take
   about 400 MB.
9. **Secrets** are in `.env` only, never in git. `.env.example` lists the names.
10. **`data_new.zip` is not in the repository.** It is somebody else's list of career sites. Its useful
    boards are already in `jobs/boards/boards.csv`.

## Try it

```sh
uv sync
uv run playwright install chromium
cp .env.example .env                # DATABASE_URL, ADMIN_TOKEN, LLM_ALT_API_KEYS
uv run lynx db upgrade
uv run lynx jobs import             # loads the 2,031 boards; reads none
uv run lynx jobs scrape --board cred --board capgemini   # no model
uv run lynx jobs format --limit 20  # a call or two of the model
uv run lynx jobs status             # counts, database size, model calls and tokens of the last day
uv run python server.py             # http://127.0.0.1:8000
```

`/` leads to `/jobs/` (create an account there), `/jobs/admin/` asks for `ADMIN_TOKEN`, `/nitt/` is open.

## What is new

### Jobs app (`jobs/`, docs in `docs/jobs.md`)

- **Three levels of scraping, none of which needs a model, then Claude.**
  1. Plain requests: 15 adapters for job platforms (Ashby, Breezy, CareerPuck, Eightfold, Greenhouse,
     Jobvite, Lever, MyNextHire, Oracle, Phenom, Rippling, SmartRecruiters, SuccessFactors, Taleo,
     Workday; `jobs/adapters/`), and `generic.py` for any other site.
  2. Playwright (`browser.py`), when a page needs JavaScript.
  3. Claude (`claude.py`, `claude_queue.py`), when both failed. It writes a scraper once; after that the
     saved script runs without a model.
  What worked for a board is remembered. A site that blocks us is not worked around, nor sent to Claude.
- **Claude works through GitHub, so the server holds no Claude sign-in.** The worker opens an issue in a
  private repository, a cloud task answers with a pull request, and the script is checked, tried in the
  script runner and saved. 24 hours to answer, three open requests at most. With auto-accept on, the worker
  tests every commit of the pull request on the real site and writes back a report, so Claude corrects its
  script until it works (8 tries, 6 hours); the worker must be running. Without it, one second try.
  - `JOBS_CLAUDE_AUTO_SEND`: `false` (default) waits for an admin, who sends one, several or all sites.
  - `JOBS_CLAUDE_AUTO_ACCEPT`: `false` (default) puts a script live when a person merged it, `true` as soon as
    it passes the checks. With both `true`, code nobody read runs on the server. It runs in a process of
    its own without secrets, which is not an OS sandbox.
  - Setup, with the task's prompt: "Claude" in `docs/jobs.md`.
- **Parallel and polite.** Up to 256 boards and 200 requests at once, with a lane per platform and per
  Workday server group, and a pace per host that speeds up while answers are quick and slows at a refusal.
  Some platforms count all companies on their servers together, so those share a pace. Workday, by server
  group: from 2 a second up to 6.7, slower for 3 minutes when it refuses (wd1 bears about 3). Eightfold:
  2 a second. Phenom: 4 a second, as 6.7 were refused after 4 minutes.
- **One processor core is the other limit.** A run is one process. With 200 hosts at once it managed 61
  requests a second, most of it spent on new connections, cookies of other sites and looking through the
  connections. Each host now has its own connections and cookies: 206 a second in the same test.
- **Refused job pages.** After 5 failures in a row, whatever the error, the rest are left for the next
  run. The jobs are kept, and none counts as closed. Workday's 403 on one job means that it is closed.
- **Time limits.** 30 minutes for a list, then 90 for its texts. Before, both shared one limit, so that
  Accenture's list used it up and none of its 17,800 jobs got a text.
- **Batched writes.** Many boards are saved in a few statements. An unchanged job is not written again.
- **Only jobs in India.** Freshers are tagged. Postings older than a year are left out. A job is removed after two
  complete reads without it, and a listing that shrinks by more than half is not believed at first.
- **Formatting (`formatter.py`, `layout.py`).** Each distinct text goes to the model once, by the hash of
  the raw text, about 20 to a call. The model only says which block belongs where and names the facts;
  the code builds the text from the original words, and drops a salary or experience whose numbers are
  not in it. Calls are spread over all keys and models.
- **Search (`index.py`, `query.py`).** A local SQLite file, refreshed every minute, answers in 3 to 8 ms at
  over 90,000 results, with facets, spelling, suggestions, and phrases that set filters ("remote java
  pune"). Postings with the same employer, title, text and place show as one. No embeddings, by the owner's decision.
- **Trackers (`trackers.py`).** Saved searches with a daily email, when SMTP is set up.
- **Worker, commands, API.** `worker`, `scrape`, `format`, `claude-list`, `claude-send`, `claude-run`, `index`,
  `status`, `import`, `discover`, `prune`. The routes follow `docs/jobs-api.md` and need sign-in; that
  page also lists what was added to the contract: `suggest`, `stats`, facets, `similar`, the admin routes.
- **Left out by the owner's decision:** AI chat and AI search.

### Boards (`jobs/boards/boards.csv`)

- 2,031 boards. 205 came from checking about 12,900 links of `data_new.zip` for jobs in India.
- Cleaned on 2026-12-25, from 2,834:
  - 110 second sites of a company that is listed already. The one that is kept up and has the most
    jobs stayed. Companies with different jobs on two sites (Maersk, Blackstone, Sabre) keep both.
  - 758 accounts that posted nothing anywhere for over a year, tests, and local employers abroad.
  - Cognizant's and Infosys's own sites, which have bot protection. A small Workday site of Cognizant's stayed.
  - Site codes as names ("Eofh" is Tata Capital, "Icfcjb" Honeywell Aerospace) became the companies'.
  - 68 well-known employers were added, such as EY, Mahindra, HSBC, Nomura and Mercedes-Benz. Capgemini is
    read from its own feed now, no longer a case for Claude.
- Large employers that no level could read: IBM, TCS, UBS, ICICI Bank, Airtel, Jio, Tech Mahindra,
  Persistent, Coforge, McKinsey, NXP, BMW, EPAM, Zepto, Myntra, Nykaa, Delhivery, Juspay.
  ServiceNow, ADP, BNP Paribas, Schneider Electric and Bajaj Finserv refuse robots.
- Added on request: Wipro (5,108 jobs in a trial read), HCLTech (10,926), Deloitte (2,548), Zoho (2),
  Cognizant (blocked us, removed since). Google, Amazon, Microsoft, Adobe and NVIDIA are in the list and were read.
- 16 scrapers written for single sites were **removed** on request: accenture-india, amazon-india,
  apple, arm, atlassian, d-e-shaw-india, ericsson, flipkart, goldman-sachs, google-india, infosys, intuit,
  meta, sap-india, swiggy, synopsys-india. The general levels read most of these sites. Lost by it:
  Infosys (974 jobs, removed since) and SAP (86), which refuse us, and part of Meta (14 of 35).

### Pages

- **Shared look, `lynxlib/web/ui/`, served at `/ui/`:** colours, type, controls, icons, fonts, sign-in, and
  helpers that put text on a page only as text. No build step and no framework.
- **`/jobs/`:** job cards on the left, the open job beside them; on a phone it opens over the list. Common filters are
  always visible. Pay shows only when known. Trackers, links to share, `j`/`k` keys, light and dark.
- **`/jobs/admin/`:** the sites no scraper could read, by state, with buttons to send or dismiss.
- **`/nitt/`:** a question box whose answers link to their numbered sources, and the list of notices with a
  title search. No sign-in, like the routes behind it. It only calls the existing `/api/nitt` routes.
- Company logos are coloured initials: real ones would come from another host, which the page's security
  policy refuses and which would learn what people look at.
- Colours, fonts and controls are from the team's Figma file; the layout differs from it on purpose
  (`docs/jobs-design.md`).

### `lynxlib`

General code went into the library, as `docs/guidelines.md` asks, each part with tests and docs.

| Block | New |
| --- | --- |
| `core` | `lanes` (many items at once, slow kinds apart), `repeat` (a step for ever) |
| `fetch` | `AsyncFetcher` (many hosts, a pace for each, public addresses only), `SharedPace`, reply and sitemap helpers, `canonical_url`, `registrable_domain` |
| `db` | `batch`: many rows as one parameter, and a writer that saves in batches |
| `documents` | `blocks`, `dom`, `embedded`, `feed`; Indian salaries, cities and places; `soften_capitals`, `strip_contacts`, `digest` |
| `llm` | `slots` (several keys and models, each at its quota), `partial` (a reply that was cut off) |
| `records` | `batch.sync_many`, `changes`, `keep_known`, `opaque` |
| `registry`, `review` | `apply_entries`, `disable_missing`, `batch`; `open_reviews`, `resolve_reviews` |
| `search` | `local`, `local_sync`, `words`: the local index |
| `alerts` | digests over a local index |
| `listing` (new block) | finds a site's list of records by rules, or in a browser |
| `agent` | `oneshot` (one request for a script, and its trial), `handoff` (through GitHub) |
| `scripts` | `run_source`, `add_version`, a check of the domains a script names, known items skipped, `complete` |
| `accounts` | `routes`: register, login, logout, me |
| `web` | `pages`, `replies` (ETag), `ui/` |
| `cli` | `positive`, `safe_errors` |

New settings of the library: `LLM_MODELS`, `LLM_KEY_RPM`, `LLM_KEY_TPM`, `LLM_QUOTA_RESET_TZ`, `SDK_PER_HOST`.
Unset, they change nothing. The app's are `JOBS_*` and `GITHUB_TOKEN` (`jobs/settings.py`).

### What the NITT app may notice

- `server.py` also mounts `/api/auth`, `/api/jobs`, `/ui/`, `/jobs/`, `/nitt/`, and `/` now leads to `/jobs/`.
- For scraper scripts: an error page from a server now counts as a failure, not as an empty list;
  "load more" stops at a hidden or disabled button; a run that stops at `max_pages` counts as incomplete.
- Existing tests that had to change: `test_usage_db.py` used `0004` as a migration that does not exist (now
  `9999`), `tests/nitt/test_routes.py` listed every route of the server (it now leaves out `/api/auth` and
  `/api/jobs`), `test_scripts_run.py` (2 lines), and `conftest.py` (knows the new tables and settings).
  Other existing tests only got additions.

### Server files

`Dockerfile`, `docker-compose.yml`, `.dockerignore`, `.env.example`: one image for `server` and `worker`, with
Redis, and a `setup` step that migrates and imports the boards. Steps: "Running it on a server" in `docs/jobs.md`.

### More filters (migration 0005)

- New: level, industry, degree, branch, passing-out year, CGPA, shift, benefits, closing date, travel, relocation,
  walk-in, for women, pay is shown. A job's page also shows the percentage of marks asked for.
- All but level and "pay is shown" come from the formatting step and are empty until it has run. The model is told
  to leave out what it is not sure of, and `jobs/facts.py` drops what the posting has no words for.
- Text about the company is now cut at 400 characters instead of 700.
- Migration 0006 adds `key_duties` and `key_needs`: short key points, shown before the full text, which is one
  click away. `jobs/points.py` drops a point that no line of the posting bears out. Having the model reword the
  whole text was tried first and dropped: most of its short lines lost facts.
- The prompt was tried on 2026-12-25 with 28,500 tokens on 30 real postings picked for their traps, some of them twice.
  Wrong answers of the first round (a bank serving walk-in customers as a walk-in interview, "office" in a place
  name as on-site work, "internal" as intern) are gone and tested for. `degree` and `shift` are asked for each
  time, with "none" as an answer: left optional, plain ones were missed. An industry needs a quote.
- 209 answers were stored first (the 200 newest postings, and nine from before). Checked against the texts, the
  years were right wherever a posting did not contradict itself. A text cost 1,300 tokens.
- Years, branch and industry are asked for each time now, with "none" as an answer, like `degree` and `shift`.
- The search index has a new layout: the first sync after the update builds it anew.
- Jobs are formatted by NVIDIA NIM alone, through the `LLM_ALT_*` settings (`docs/lynxlib/llm.md`). Gemini, which did it
  before, is no longer used, and what counted its keys and models is gone from `jobs/`. NVIDIA was chosen after a trial,
  whose free tier is for testing only: of 13 models only `nemotron-3.5-super-vl-120b-a12b` was fast and right enough.
  With the final prompt, on 30 postings that it was not tuned on, with a hand-made key of about 95 facts: Gemini
  (30 in a prompt) 91 right, 3 missed, 1 wrong, category 26 of 26. Nemotron (15 in a prompt) 90, 4, 0 and 26 of 26,
  with more key points, skills and benefits. One posting in a prompt gives Nemotron 91, 3, 2 and 25 of 26, and the
  most key points, but takes 15 times the calls. Differences this small are chance. Its thinking mode is no use here:
  it spends all its output on thinking. Its server takes one prompt a call. 12 calls at once were accepted.
  `.env.example` has the values for it.
- What a model must know has to stand in the prompt: some servers use the schema only to hold back wrong output, and
  the model never sees it. And what is optional in the schema gets skipped, so years, job type, work mode, branches,
  benefits and industry are asked for each time, with "none" or -1 as an answer.

### The model decides, not rules (migration 0008)

- The owner's rule: where many conditions would be needed, the model decides. Before, places, employers, titles, the level,
  posting dates, freshers, and partly job type and work mode came from lists of words in the code. Those are gone.
  The table in "What the model decides" of `docs/jobs.md` says what comes from where now.
- "Where" and "Office" on a job's page are one "Location"; the "Openings" line is gone. "Posted 30+ days ago" is
  shown as that, not as 30 days.
- Jobs whose text was not formatted yet are hidden.
- Tried on 2026-12-26 with `nemotron-3.5-super-120b-a12b` on texts that were not formatted yet, saving nothing: 120
  postings, 360 places, 120 titles, 60 employers, 99 dates. In the last round of each, all were answered and every
  posting was usable. The answers were read by hand, not measured against a key.
- A full load needs some 520 more calls than before, for about 30,000 short texts.
- Then run for real on 18 boards: 382 jobs, 347 texts, none failed, read next to the raw texts. Three things were
  wrong and changed. Titles lost useful parts ("Architect, Backend Cloud Platform" became "Architect"), so the
  model now copies a title and only leaves listed things out. Levels came from the years in the text, so title and level are
  read from the title alone, never with the text, and a level needs a word of the title (0009). "Rotational weekly offs",
  on-call duty and 24x7 services counted as rotating shifts, and no longer do.
- Seen and left: a title may keep a region or a business unit, and a title with two ranks ("Senior Technical Lead") may get
  either level.

### Database (migration 0004)

- The app's: `jobs`, `job_changes`, `job_texts`, `job_sites`.
- The library's, for all apps: `sites`, `scraper_versions`, `scrape_runs`, `review_items`, `users`, `sessions`,
  `saved_searches`, `digest_log`.
- All with row level security. A description is stored once, however many jobs share it, and its text is
  dropped once it is formatted: the hash, the key points and the facts stay. Only a text without key
  points is kept. So a formatted text cannot be formatted again without its raw text; those of 2026-12-25 are in
  `data/backup/raw-texts-2026-12-25.db` on the machine that ran it, not in the repository.
- A full load on 2026-12-26 (135,977 jobs, 88,781 texts) reached 473 MB: all raw texts were stored in 1.5 hours and
  formatted over 10, and Postgres does not give the room of deleted texts back. Since then scraping waits while 10,000
  texts wait for the model, and stops at 440 MB ("Room in the database" in `docs/jobs.md`). The worker also formats in
  rounds of 3,000, as new titles were only read when a round began.
- That database was brought to 315 MB by `data/backup/free_space.py` (not in the repository; stop the worker first): it
  saves the waiting texts to a file, clears them, moves the few long key points out of the way, vacuums, and puts the texts
  back. Without moving those nothing is freed: one value at the end of that area holds all of it.

## How it got here

1. The pipeline was built as a separate app from an earlier experiment, whose old tables were wiped.
2. Full reads of all boards on 2026-12-23, without a model: 123,310 jobs, 114,983 with text, 355 MB. The first
   took about an hour, the last 22 minutes. These figures are from **before** the move onto the library.
3. `main` was pulled with its rules, and the app was moved onto `lynxlib`. Its Python went from 12,234 to
   7,571 lines. Recorded replies of 79 sites gave the same 950 jobs before and after, and 196 of 196
   searches gave the same results.
4. The Claude level first ran a command on the machine. It now goes through GitHub.
5. The jobs tables were wiped again on 2026-12-24 and rebuilt with migration 0004.
6. The pages were redesigned, and the NITT page was added.

## Still to do

1. **Server.** The network and the SSH key at Oracle (Mumbai, free ARM size: 2 cores, 12 GB) are ready, but
   Oracle has had no free machine so far. A retry runs on the owner's computer. Then: upload, build the image,
   put Caddy with HTTPS in front, set `TRUST_PROXY_HEADERS=true`, and start with small steps, not the worker.
2. **First real request to Claude.** The private repository, its token (it expires in January 2027) and the
   cloud task exist. The issue trigger, network access and the GitHub App were not verified. Flipkart is a
   good first case.
3. **Look at the formatting** of 20 to 200 texts before the rest. A full load is some 79,000 texts, about
   6,000 calls.
4. **Connect the Jobs database** to the server that runs both apps: [how to](#connect-the-jobs-database).
5. **Emails:** `EMAIL_ENABLED`, `SMTP_*`, `APP_BASE_URL`.

## Known problems

- Until its text is formatted a job is not shown, so the pages start nearly empty after a scrape from nothing.
- A scrape from nothing took at least 1 h 45 min on 2026-12-25; 65 to 80 minutes were expected from the measured
  paces, and why it took longer was not looked into. Two groups of servers decide it: Accenture, 17,800 jobs at 5 a second, and the 242 companies on Workday's
  wd1, 10,600 requests at about 3 a second. The rest should be done after some 35 minutes. A scrape on top
  of what is stored opens only new jobs and takes about 20 minutes.
- Google's texts can start with a stray letter ("XNote:"), from an icon on its page.
- A few jobs abroad of Meta and Synopsys are taken for India.
- Some sites refuse us (Netflix, NetApp, SAP, TCS). AMD did not answer at all.
- About half of Kotak's jobs and most of Fortis, Startek, Aster and Havells have no text at the source.
- `uv run pytest` over everything stops at once: `tests/lynxlib/test_cli.py` and `tests/nitt/test_cli.py` have the
  same name. That was so before this branch. Run `tests/lynxlib`, `tests/nitt` and `tests/jobs` one by one.
- More limits are at the end of `docs/jobs.md` and of each page in `docs/lynxlib/`.

## Checks

On 2026-12-26, with the React app connected: ruff, mypy and all backend tests pass, and 35 tests of `frontend/`.

On 2026-12-25:

- `ruff check`, `ruff format --check` and `mypy` (strict) pass.
- All tests pass: 2,561 in `tests/lynxlib`, 464 in `tests/nitt`, 755 in `tests/jobs`. Skipped: 0.
- The pages were clicked through in a browser with made-up data, at desktop and phone size. The real server
  serves them all. Real jobs and real NITT answers were not looked at in the new design.
