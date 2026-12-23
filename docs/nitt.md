# NITT app: plan

Status: planned, not built. It does everything the earlier NITT backend (the `geese` repository) did, as
a thin app on `lynxlib`, with less model use. It adds only an answer cache and an admin token. Where
this page and the library differ by then, follow the library's pages.

Read `docs/guidelines.md` and `docs/architecture.md` first.

## Routes, under `/api/nitt`

| Route | Access | Body → answer |
| --- | --- | --- |
| `POST /query` | open | `{question, history: [{question, answer}]}` → `{answer, sources: [{type, title, url}]}` |
| `GET /notices` | open | notices, newest first |
| `GET /notices/{id}` | open | `{notice, versions}` |
| `GET /pages`, `GET /pages/{id}` | open | site pages, newest first |
| `POST /crawl` | admin token | `{pages_found}` |
| `POST /ingest` | admin token | notices: `{new, changed, unchanged, failed}` |
| `POST /ingest/site` | admin token | pages: `{scraped, unchanged, skipped, failed}` |
| `POST /flush` | admin token | what was deleted |

- `type` of a source is `notice` or `page`.
- A question has 1 to 1,000 characters. The history may have any length: only the last 3 turns are read,
  so a long chat never fails.
- An update started while another runs is refused with 409.

## Commands

`uv run lynx nitt crawl | ingest-site | ingest-notices | refresh | flush | reembed`

- `refresh` crawls, then ingests pages, then notices. It stops at the first step that fails.
- `--max-pages N` limits new pages. `--redo-scans` converts old scans again (costs credits).
- `flush` deletes only with `--yes`; without it, it says what it would delete.

## Tables

Existing data stays valid: the names, columns and hashes are those of `geese`.

| Table | Columns |
| --- | --- |
| `notice` | `id`, `canonical_url` (unique), `title`, `published_at`, `current_hash`, `version_count`, `first_seen_at`, `last_checked_at` |
| `noticeversion` | `id`, `notice_id`, `version_no` (unique per notice), `content_hash`, `raw_snapshot_key`, `text`, `created_at` |
| `sitepage` | `id`, `url` (unique), `title`, `content_type`, `snapshot_key`, `content_hash`, `last_scraped_at` |

- Chunks and vectors are the library's `chunk` table: corpus `nitt`, sources `notices` and `site_pages`.
- Stored times are naive UTC here, as in the old data. "Today" is that of `Asia/Kolkata`.
- The migration creates a table only if it is missing, turns on row level security, and sets up Supabase
  Realtime for notices only where Supabase's roles exist. Its downgrade leaves the tables alone.

## Modules

| Module | Holds |
| --- | --- |
| `models.py` | the three tables |
| `rules.py` | site addresses, `CrawlRules`, the check for an error page served as 200 |
| `parse.py` | links of the notice lists, attachments, a notice's heading |
| `settings.py` | `NittSettings`, such as the path of the sitemap file |
| `app.py` | `Nitt`: deps, store, corpus, fetcher and converter in one object; building it connects to nothing |
| `ingest.py` | `ingest_notices`, `ingest_site` |
| `operations.py` | `crawl`, `update_notices`, `update_site`, `refresh`, `flush`, `reembed` |
| `answers.py` | the prompts, the "latest notices" rule, `build_answerer` |
| `routes.py`, `cli.py` | thin, over the above |

It uses `fetch`, `crawl`, `documents`, `storage`, `retrieval`, `db`, `cache`, `llm`, `web`, `cli` and `core`.

### Three additions the library still needs

1. `Database.exclusive(name)`: one holder per name across all processes, `Conflict` at once if taken. A
   transaction-level advisory lock on a connection of its own.
2. `FileStore.get(key)`: a stored file's bytes, or None.
3. `Corpus.reindex()`: rebuilds the vector index, needed after embedding everything again.

## Ingestion rules

1. **Fail before spending.** Check the model's settings and the bucket before the first item.
2. **Stop or go on.** A missing or refused key, a used-up quota, bad settings and a storage failure end
   the run, and what is done is kept. Any other error is logged, counted, and left for the next run.
3. **Unchanged is free.** A document whose hash is the same is neither converted nor embedded. The first
   run on old data must find it unchanged.
4. **OCR is paid for once, and covers every page.** A complete conversion is stored in the bucket, under
   `converted/`, before anything is embedded, and looked up there first.
5. **An incomplete conversion is marked** `incomplete:<hash>`: usable now, converted once that is
   possible, and not embedded again on every run until then.
6. **Order for one item:** convert, upload the raw file, embed (reusing unchanged chunks), then one short
   transaction for the row, the version and the chunks.
7. **Bad files.** An error page is never stored as a notice. A dead or damaged attachment is left out with
   a warning; other attachment errors fail the notice. A file that is neither HTML nor PDF fails.
8. Raw files keep their old keys, under `notices/` and `pages/`.
9. A flush raises the corpus version, so that cached answers go too. It clears the database even when
   storage is down, and says so.

## Answers

- Only cited sources are listed, renumbered to match the text.
- A question about the latest notices also gets the opening of the 8 newest, by publication date.
- The answer cache goes by the question, the shortened history, the day and the corpus version. Entries
  last 24 hours. "I don't know" is not cached. Differently worded questions never share an answer.

| Waste in the old backend | Now |
| --- | --- |
| a repeated question is embedded and answered again | answer cache |
| a repeated search is embedded again | cached query vectors |
| "latest notices" can send one chunk twice | duplicates removed |
| title and headings repeated on every chunk | sent once per source |
| a changed document embeds all its chunks | vectors of unchanged chunks reused |
| no limit on answer length or reasoning | output limit, reasoning off |
| retries after the daily quota is gone | the library's retry rules |

## Order of work

1. The three library additions, and, beside them, tables, rules and parsing.
2. Ingestion; answers and routes.
3. Operations and commands.
4. Run instructions, a review of the whole app, and a live check.

Each step comes with tests, against a fake site, a fake model and a fake store. Most important to test:
two updates at once, keys that fail partway, error pages and damaged files, scans without an OCR key,
and long chats or questions while the model is down.

## Before the first live run

- It costs credits and writes to the real database: a person starts it.
- The old vectors came from another embedding call, so everything is embedded again once: migrate, ingest,
  then `reembed`. Until that is done, search finds only new rows.
- Settings have new names (`GEMINI_*` and `SCRAPY_*` are ignored): see `docs/lynxlib/settings.md`.
- Start with a small `--max-pages`, and check one scan of more than 10 pages.
