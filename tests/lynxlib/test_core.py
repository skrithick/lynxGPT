from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from pydantic import Field

from conftest import _PREFIXES
from lynxlib.core.config import BaseConfig, CsvList, split_csv
from lynxlib.core.errors import (
    ConfigError,
    ExitCode,
    LLMAuthError,
    LLMCallError,
    LLMQuotaError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from lynxlib.core.log import JsonFormatter, bind, configure_logging, get_logger
from lynxlib.crawl import CrawlSettings
from lynxlib.documents import DocumentSettings
from lynxlib.fetch import FetchSettings
from lynxlib.llm import LLMSettings
from lynxlib.retrieval import RetrievalSettings
from lynxlib.storage import StorageSettings


class SampleConfig(BaseConfig):
    sample_value: str = "default"
    sample_list: CsvList = Field(default_factory=list)


def test_json_log_line_has_context_truncation_and_redaction() -> None:
    log = get_logger("test")
    records: list[logging.LogRecord] = []

    class H(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    lg = logging.getLogger("lynx.test")
    lg.addHandler(H())
    lg.setLevel(logging.DEBUG)
    with bind(run_id=7, site="acme"):
        log.info("run.voided", "Run voided", reason="timeout", password="hunter2", body="x" * 500)
    log.debug("dbg", "debug line")
    out = json.loads(JsonFormatter().format(records[0]))
    assert out["event"] == "run.voided"
    assert out["component"] == "test"
    assert out["msg"] == "Run voided"
    assert (out["run_id"], out["site"], out["reason"]) == (7, "acme", "timeout")
    assert out["password"] == "***"
    assert len(out["body"]) < 340
    assert out["ts"].endswith("+00:00")
    third = logging.LogRecord("other", logging.WARNING, "f", 1, "plain %s", ("x",), None)
    assert json.loads(JsonFormatter().format(third))["event"] == "thirdparty.log"


def test_configure_logging_sets_levels() -> None:
    configure_logging("DEBUG")
    assert logging.getLogger("lynx").level == logging.DEBUG
    assert logging.getLogger("openai").level == logging.WARNING


def _formatted(msg: str, exc: BaseException | None = None, **fields: object) -> str:
    info = (type(exc), exc, exc.__traceback__) if exc else None
    record = logging.LogRecord("lynx.test", logging.ERROR, "f", 1, msg, None, info)
    record.lynx = ("test", "event", fields)
    return JsonFormatter().format(record)


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("postgresql://user:hunter2@db.test:5432/x", "postgresql://***@db.test:5432/x"),
        ("redis://:hunter2@127.0.0.1:1/0", "redis://***@127.0.0.1:1/0"),
        ("postgresql://u:hun/t@r2@db.test/x", "postgresql://***@db.test/x"),
        ("https://hunter2@host.test/a", "https://***@host.test/a"),
        ("http://host.test:8080/users/a@b.test", "http://host.test:8080/users/a@b.test"),
        ("http://host.test/a and me@b.test", "http://host.test/a and me@b.test"),
    ],
)
def test_log_lines_hide_url_credentials_and_keep_the_host(url: str, shown: str) -> None:
    try:
        raise ValueError(f"cannot reach {url}")
    except ValueError as exc:
        line = _formatted(f"at {url}", exc, one=url, many=[url], nested={"u": url}, obj=exc)
    out = json.loads(line)
    assert out["msg"] == f"at {shown}"
    assert (out["one"], out["many"], out["nested"]) == (shown, [shown], {"u": shown})
    assert out["obj"] == f"cannot reach {shown}"
    assert shown in out["exc"]
    assert f"ValueError: cannot reach {shown}" in out["trace"]


def test_a_password_is_hidden_before_a_value_is_cut() -> None:
    value = f"{'x' * 280} postgresql://user:{'s3cret' * 20}@db.test/x"
    assert "s3cret" not in _formatted("m", detail=value)


def test_a_long_traceback_keeps_its_end() -> None:
    try:
        raise ValueError("x" * 10_000 + " the last words")
    except ValueError as exc:
        trace = json.loads(_formatted("m", exc))["trace"]
    assert 4000 <= len(trace) <= 4001
    assert trace.rstrip().endswith("the last words")


def test_split_csv_cleans_values() -> None:
    assert split_csv(" a, \"b\" ,,'c', a,") == ["a", "b", "c"]
    assert split_csv(["x"]) == ["x"]


def test_env_file_is_chosen_when_settings_are_created(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = tmp_path / "settings.env"
    env.write_text('SAMPLE_VALUE=from-file\nSAMPLE_LIST="a, b,a"\nUNKNOWN=1\n', encoding="utf-8")
    monkeypatch.setenv("LYNX_ENV_FILE", str(env))
    loaded = SampleConfig()
    assert (loaded.sample_value, loaded.sample_list) == ("from-file", ["a", "b"])
    assert SampleConfig(_env_file=None).sample_value == "default"


def test_llm_errors_carry_http_status() -> None:
    errors = (LLMRateLimitError, LLMTimeoutError, LLMAuthError, LLMQuotaError)
    assert [e("m").http_status for e in errors] == [429, 504, 503, 429]
    assert all(issubclass(e, LLMCallError) for e in errors)
    assert [e("m").code for e in errors[:3]] == ["llm_rate_limited", "llm_timeout", "llm_auth"]


def test_config_error_is_a_usage_error() -> None:
    error = ConfigError("DATABASE_URL is not set")
    assert (error.code, error.exit_code, error.http_status) == ("config", ExitCode.USAGE, 503)


@pytest.mark.parametrize(
    "block",
    [
        CrawlSettings,
        DocumentSettings,
        FetchSettings,
        LLMSettings,
        RetrievalSettings,
        StorageSettings,
    ],
)
def test_no_block_setting_of_the_developers_reaches_a_test(block: type[BaseConfig]) -> None:
    kept = [name for name in block.model_fields if not name.upper().startswith(_PREFIXES)]
    assert kept == []  # conftest removes the variables with these prefixes
