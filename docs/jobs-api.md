# Jobs app: API endpoints

Status: built, except the assistant. How the app works and runs is in [jobs.md](jobs.md).

Everything of the Jobs app is under `/api/jobs`, so that it shares a port with the NITT app without
clashes. Account routes are shared by all apps, under `/api/auth`. "Before" is the path in the
standalone Jobs backend; bodies and answers stay as they were there unless noted.

All routes need a signed-in user (`Authorization: Bearer <token>`), except register and login. The
admin routes need the operator's token instead. Errors are
`{"error": {"code", "message", "details"?}}`. `/api/openapi.json` has every type.

## Jobs, under `/api/jobs`

| Route | Does | Before |
| --- | --- | --- |
| `GET /api/jobs` | list and search: `q`, `sort` (`relevance`, `newest`), `limit`, `offset`, and the filters below → `{items, total, limit, offset}` | same |
| `GET /api/jobs/{job_id}` | one job with its latest changes | same |
| `GET /api/jobs/changes` | change feed: `kind` (`added`, `updated`, `removed`), `site`, `since`, `limit` | `/api/changes` |
| `GET /api/jobs/sites` | the scraped sites | `/api/sites` |
| `GET /api/jobs/scrapers` | the scraper versions | `/api/scrapers` |

Filters: `company`, `location`, `job_type`, `experience_level`, `skills_all` (repeated or
comma-separated), `remote`, `country`, `min_salary`, `posted_after`, `site`, `include_inactive`.

- An item has `id`, `title`, `company`, `location`, `job_type`, `salary_text`, `salary_min`,
  `salary_max`, `salary_currency`, `salary_period`, `posted_at` (a day; null when the site gives none), `remote`, `country`, `url`,
  `first_seen_at`, `is_active` and `site`.
- One job adds `description` (Markdown; null once the key points replace it), `education`, `experience_level` and `changes`
  (`[{id, kind, reactivated, diff, created_at}]`). `changes` is empty while the database cannot be
  read; the rest comes from the search index.
- `job_type` is `full_time`, `part_time`, `contract`, `internship` or `temporary`. `min_salary` is in
  rupees a year. Only jobs in India are stored, so `country` is `IN`.
- A job is listed once its text was formatted; one without a text, at once.
- `limit` is at most `JOBS_MAX_PAGE_SIZE`; more is cut to it. For `changes` it is 1 to 200, 50 if
  left out.

`{job_id}` matches any single word. Declare the fixed paths before it, or `/api/jobs/sites` is
taken for a job.

### Additions

| What | |
| --- | --- |
| filters | `city`, `category`, `work_mode` (`onsite`, `hybrid`, `remote`), `exp` (years the seeker has), `fresher`, `posted_days`. `company`, `city`, `category`, `job_type` and `work_mode` may repeat: any of them matches |
| more filters | `level`, `industry`, `degree` (the lowest asked for: `school`, `diploma`, `bachelors`, `masters`, `phd`), `branch`, `grad_year`, `shift` (`day`, `evening`, `night`, `rotating`): these may repeat, any matches. `benefits`: every one must be offered. `travel`, `relocation`, `walk_in`, `women`, `salary_shown`: `true` or `false`; a job that says nothing is in neither. `cgpa` (the seeker's, out of 10) leaves out jobs that ask for more. `closing_days`: the last day to apply is within so many days |
| `sort=salary` | the best paid first |
| the page | `took_ms`, `corrected` (the query as it was understood, or null), and on the first page `facets`, each `[[value, count]]`: `city`, `company`, `category`, `job_type`, `work_mode`, and those of "more filters" but `cgpa` and `closing_days` |
| an item | `cities`, `work_mode`, `category`, `experience_min`, `experience_max`, `skills`, `summary`, `fresher`, `closes_on` (a date), `industry`, `posted_or_older` (true for "30+ days ago": `posted_at` is then the latest day it can be). `location` is in one form for all: "Bengaluru, Karnataka; Delhi", or "India" |
| one job | `similar`: up to 6 items. `degree`, `branches`, `benefits`, `shift`, `travel`, `relocation`, `cgpa_min`, `marks_min` (per cent), `grad_years`, `walk_in`, `women`: null or empty where the text does not say. `key_duties` and `key_needs`: short key points to show before `description`; both may be empty |
| `GET /api/jobs/suggest?q=` | `{suggestions: [{kind, text}]}`, `kind` being `title`, `company`, `skill` or `city` |
| `GET /api/jobs/stats` | `{jobs, companies, added_today, synced_at}` |

The list and the suggestions carry an `ETag`, and a browser may keep them for 30 seconds. 503
`unavailable` means that the search index is still being built.

## Trackers

| Route | Does | Before |
| --- | --- | --- |
| `GET`, `POST /api/jobs/trackers` | list, create (201) | `/api/trackers` |
| `PATCH`, `DELETE /api/jobs/trackers/{id}` | change, delete (204) | `/api/trackers/{id}` |
| `GET /api/jobs/notifications/status` | the user's email digests | `/api/notifications/status` |

A tracker is `{id, company, role_keywords, location, job_type, experience_level, skills,
min_salary, remote, active, email_enabled, inapp_enabled, created_at}`. It needs at least one
field to match by (422). A job matches when it passes every field; of `role_keywords` one in the
title is enough. A change touches only the fields sent, and null clears one.

`email_enabled` is the daily mail and `inapp_enabled` the notifications on the website
([below](#notifications)); each is on for a new tracker, and works without the other. `active: false` stops both.

The status is `{enrolled, watermark, next_digest_at, last_digest: {status, job_count,
created_at} | null, email_enabled}`.

## Notifications

For all apps, at `/api/notifications`, with the user's token. The routes are the library's
([alerts](lynxlib/records.md#lynxlibalerts)); `server.py` gives them each app's news.

| Route | Does |
| --- | --- |
| `GET /api/notifications` | `{items: [{source, id, title, detail, at, read}], unread, missing}`, newest first |
| `POST /api/notifications/read` | `{source, id}`: one is read (204) |
| `POST /api/notifications/read-all` | `{up_to: {source: at}}`: all up to the newest shown of each source (204) |

`source` is `jobs`, new jobs that the user's trackers match, `id` being the job's, or `nitt`, new notices, the
same for everyone. `missing` names a source that could not be asked, as `jobs` while the search index is being built.
Mail has no part in it: what was mailed stays unread here, and what was read here is still mailed.

## Assistant: not built, by the owner's decision

| Route | Before |
| --- | --- |
| `POST /api/jobs/search/ai` | `/api/search/ai` |
| `GET`, `POST /api/jobs/chat/sessions` | `/api/chat/sessions` |
| `DELETE /api/jobs/chat/sessions/{id}` | `/api/chat/sessions/{id}` |
| `GET`, `POST /api/jobs/chat/sessions/{id}/messages` | `/api/chat/sessions/{id}/messages` |

## Accounts, under `/api/auth`

| Route | Does | Before |
| --- | --- | --- |
| `POST /api/auth/register` | `{email, password}` → `{token, user}` (201) | same |
| `POST /api/auth/login` | `{email, password}` → `{token, user}` | same |
| `POST /api/auth/logout` | 204 | same |
| `GET`, `PATCH /api/auth/me` | the user; `{profile}` changes the profile | `/api/me` |
| `POST /api/auth/me/password` | `{current_password, new_password}` (204) | `/api/me/password` |
| `DELETE /api/auth/me` | `{password}` (204) | `/api/me` |

`user` is `{id, email, profile, is_admin}`.

## Admin, under `/api/jobs/admin` (an addition)

The `X-Admin-Token` header must equal `ADMIN_TOKEN`; while that is empty the routes answer 403.

| Route | Does |
| --- | --- |
| `GET /sites?state=` | sites that no scraper could read → `{items: [{slug, company, url, state, reason, fail_streak, last_run_at, note}], total, counts}` |
| `POST /sites/claude` | `{slugs}` or `{all: true}` (every waiting site) → `{approved}` |
| `POST /sites/dismiss` | `{slugs}`: stop trying them → `{dismissed}` |

`state` is `waiting` (needs a decision), `approved` (sent, not finished), `failed` (Claude could
not) or `done` (runs on Claude's script).

## Not carried over

- `/api/notices/*`: it passed requests on to the NITT backend. A frontend calls `/api/nitt` itself.
- The other `/api/admin/*` routes. Operators use commands.
- `/api/me/resume`: it was never implemented.
