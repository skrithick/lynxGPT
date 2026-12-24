# Jobs app: API endpoints

Status: planned for this repository. This page fixes only the routes; how the app works inside is up to
whoever builds it, within `docs/guidelines.md`.

Everything of the Jobs app is under `/api/jobs`, so that it shares a port with the NITT app without
clashes. Account routes are to be shared by all apps, under `/api/auth`; they are not built yet.
"Before" is the path in the standalone Jobs backend; bodies and answers stay as they were there
unless noted.

All routes need a signed-in user (`Authorization: Bearer <token>`), except register and login.

## Jobs, under `/api/jobs`

| Route | Does | Before |
| --- | --- | --- |
| `GET /api/jobs` | list and search: `q`, `sort` (`relevance`, `newest`), `limit`, `offset`, and the filters below → `{items, total, limit, offset}` | same |
| `GET /api/jobs/{job_id}` | one job with its latest changes | same |
| `POST /api/jobs/search/ai` | `{query, filters, exclude_ids, limit}` → `{jobs, has_more, explanation}` | `/api/search/ai` |
| `GET /api/jobs/changes` | change feed: `kind` (`added`, `updated`, `removed`), `site`, `since`, `limit` | `/api/changes` |
| `GET /api/jobs/sites` | the scraped sites | `/api/sites` |
| `GET /api/jobs/scrapers` | the scraper versions | `/api/scrapers` |

Filters: `company`, `location`, `job_type`, `experience_level`, `skills_all` (repeated or
comma-separated), `remote`, `country`, `min_salary`, `posted_after`, `site`, `include_inactive`.

`{job_id}` matches any single word. Declare the fixed paths before it, or `/api/jobs/sites` is
taken for a job.

## Trackers

| Route | Does | Before |
| --- | --- | --- |
| `GET`, `POST /api/jobs/trackers` | list, create (201) | `/api/trackers` |
| `PATCH`, `DELETE /api/jobs/trackers/{id}` | change, delete (204) | `/api/trackers/{id}` |
| `GET /api/jobs/notifications/status` | the user's email digests | `/api/notifications/status` |

## Assistant

| Route | Does | Before |
| --- | --- | --- |
| `GET`, `POST /api/jobs/chat/sessions` | list, create (201) | `/api/chat/sessions` |
| `DELETE /api/jobs/chat/sessions/{id}` | delete (204) | `/api/chat/sessions/{id}` |
| `GET /api/jobs/chat/sessions/{id}/messages` | the messages, oldest first | `/api/chat/sessions/{id}/messages` |
| `POST /api/jobs/chat/sessions/{id}/messages` | `{content}` → a stream of `token`, `tool_call`, `tool_result`, then `done` or `error` | `/api/chat/sessions/{id}/messages` |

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

## Not carried over

- `/api/notices/*`: it passed requests on to the NITT backend. Both are to run in one process, and a
  frontend calls `/api/nitt` itself.
- `/api/admin/*`: there is no admin dashboard for now. Operators use commands.
- `/api/me/resume`: it was never implemented.
