"""Base class for settings loaded from the environment and an env file."""

from __future__ import annotations

import os
from typing import Annotated, Any

from pydantic import BeforeValidator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def split_csv(v: object) -> object:
    """Split `"a, b"` into a clean list; anything but a string is returned unchanged."""
    if not isinstance(v, str):
        return v
    parts = (p.strip().strip("'\"").strip() for p in v.split(","))
    return list(dict.fromkeys(p for p in parts if p))


CsvList = Annotated[list[str], NoDecode, BeforeValidator(split_csv)]
"""A list setting written as comma-separated text rather than JSON."""


class BaseConfig(BaseSettings):
    """Settings from the environment and `LYNX_ENV_FILE` (default `.env`)."""

    model_config = SettingsConfigDict(
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,  # a rejected value may hold a password
    )

    def __init__(self, **values: Any) -> None:
        # Looked up per instance, so setting LYNX_ENV_FILE after import still works.
        values.setdefault("_env_file", os.environ.get("LYNX_ENV_FILE", ".env"))
        super().__init__(**values)
