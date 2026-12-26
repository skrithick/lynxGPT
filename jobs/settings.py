"""The app's own settings; the library's come from `deps.settings`."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, SecretStr

from lynxlib.core.config import BaseConfig


class JobSettings(BaseConfig):
    # Scraping
    jobs_boards_file: Path = Path(__file__).parent / "boards" / "boards.csv"
    # Without the word "crawler": Workday answers 429 to any user agent holding it.
    jobs_user_agent: str = "Mozilla/5.0 (compatible; LynxBot/1.0; job search)"
    jobs_http_concurrency: int = Field(200, ge=1)  # requests in flight over all boards
    jobs_http_timeout_s: float = Field(30.0, gt=0)
    jobs_http_retries: int = Field(3, ge=0)
    jobs_boards_parallel: int = Field(256, ge=1)
    jobs_browser_parallel: int = Field(2, ge=1)  # Chromium pages; each takes about 300 MB
    jobs_board_timeout_s: float = Field(1800.0, gt=0)  # for the list; a script, all of its work
    jobs_details_timeout_s: float = Field(5400.0, gt=0)  # then for the job pages, on a platform
    jobs_interval_hours: int = Field(24, ge=1)
    jobs_drop_ratio: float = Field(0.5, ge=0, le=1)  # a larger fall in count fails the run
    jobs_misses_to_remove: int = Field(2, ge=1)
    jobs_detail_refresh_days: int = Field(14, ge=1)  # how often a known job's text is read again
    jobs_removed_keep_days: int = Field(30, ge=0)
    jobs_max_age_days: int = Field(365, ge=1)  # older postings are left out as stale
    # Raw texts are large, and Postgres keeps the room of deleted ones for later texts. So no more
    # boards are read while this many wait for the model, or once the database has this size.
    jobs_waiting_texts: int = Field(10_000, ge=0)  # 0: no limit
    jobs_database_max_mb: int = Field(440, ge=0)  # 0: no limit; formatting goes on above it

    # Claude, the last tier. A site that every other tier failed on waits for an admin to send it,
    # unless `jobs_claude_auto_send` does so at once.
    jobs_claude_auto_send: bool = False
    # Whether a scraper that passes the checks goes live by itself, or once a person merged it.
    jobs_claude_auto_accept: bool = False
    jobs_claude_repo: str = ""  # "owner/name" of the private repository that Claude watches
    github_token: SecretStr = SecretStr("")

    # Formatting
    # input of one call; never more than LLM_BUDGET_AGENT leaves beside the prompt
    jobs_llm_batch_tokens: int = Field(60_000, ge=1000)
    jobs_llm_batch_jobs: int = Field(40, ge=1)
    jobs_llm_max_output_tokens: int = Field(30_000, ge=1000)
    jobs_llm_parallel: int = Field(0, ge=0)  # calls at once; 0: five for each key and model
    jobs_llm_max_attempts: int = Field(3, ge=1)  # per text, over all runs

    # Search
    jobs_index_path: Path = Path("data/jobs/index.sqlite")
    jobs_index_sync_s: float = Field(60.0, ge=0)  # 0: the API never refreshes the index itself
    jobs_page_size: int = Field(20, ge=1)
    jobs_max_page_size: int = Field(100, ge=1)
