"""Storage settings."""

from __future__ import annotations

from pydantic import SecretStr

from lynxlib.core.config import BaseConfig


class StorageSettings(BaseConfig):
    storage_endpoint: str = ""  # the S3 API's URL
    storage_access_key: SecretStr = SecretStr("")
    storage_secret_key: SecretStr = SecretStr("")
    storage_bucket: str = ""
    storage_region: str = "us-east-1"
