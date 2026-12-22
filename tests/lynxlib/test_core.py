from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from pydantic import Field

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
