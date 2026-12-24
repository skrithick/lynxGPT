"""One bucket in S3-compatible storage. boto3 blocks, so every call runs in a thread."""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import Any

from lynxlib.core.errors import ConfigError, LynxError
from lynxlib.storage.settings import StorageSettings

DELETE_CONCURRENCY = 8
_MISSING_BUCKET = ("404", "NoSuchBucket", "NotFound")
_CONTENT_TYPES = {".pdf": "application/pdf", ".html": "text/html; charset=utf-8"}


class StorageError(LynxError):
    """The storage provider refused a call or could not be reached."""

    code = "storage"
    http_status = 502


class ObjectTooLargeError(StorageError):
    """The provider refused this one object for its size; other calls may well succeed."""


def _too_large(exc: BaseException) -> bool:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status == 413 or _error_code(exc) == "EntityTooLarge"


def _error_code(exc: BaseException | None) -> str:
    """The provider's code, or the kind of failure when it gave none."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code"))
    return type(exc).__name__


class FileStore:
    """boto3 is loaded and the client built on first use."""

    def __init__(self, settings: StorageSettings, client: Any = None) -> None:
        self._settings = settings
        self._bucket = settings.storage_bucket.strip()
        self._client = client
        self._building = threading.Lock()

    async def put(self, key: str, data: str | bytes, content_type: str | None = None) -> None:
        body = data.encode("utf-8") if isinstance(data, str) else data
        if content_type is None:
            extension = os.path.splitext(key)[1].lower()
            content_type = _CONTENT_TYPES.get(extension, "application/octet-stream")
        await asyncio.to_thread(
            self._call,
            "put",
            key,
            lambda s3: s3.put_object(
                Bucket=self._bucket, Key=key, Body=body, ContentType=content_type
            ),
        )

    async def get(self, key: str) -> bytes | None:
        """The whole object, or None if there is none under `key`."""

        def read(s3: Any) -> bytes | None:
            try:
                body = s3.get_object(Bucket=self._bucket, Key=key)["Body"]
            except Exception as exc:
                if _error_code(exc) == "NoSuchKey":
                    return None
                raise
            with closing(body):
                return bytes(body.read())

        return await asyncio.to_thread(self._call, "get", key, read)

    async def list_keys(self, prefix: str = "") -> list[str]:
        def every_page(s3: Any) -> list[str]:
            pages = s3.get_paginator("list_objects_v2").paginate(Bucket=self._bucket, Prefix=prefix)
            return [obj["Key"] for page in pages for obj in page.get("Contents", [])]

        return await asyncio.to_thread(self._call, "list", self._bucket, every_page)

    async def delete(self, keys: Iterable[str]) -> None:
        """Delete every key that can be deleted, then raise if any could not."""
        wanted = list(keys)
        if wanted:
            await asyncio.to_thread(self._delete, wanted)

    async def ensure_bucket(self) -> None:
        await asyncio.to_thread(self._ensure_bucket)

    def _delete(self, keys: list[str]) -> None:
        """One request per key: Supabase Storage rejects the batch DeleteObjects request."""
        self._s3()  # a missing setting is one error, not one for every key

        def attempt(key: str) -> StorageError | None:
            try:
                self._call("delete", key, lambda s3: s3.delete_object(Bucket=self._bucket, Key=key))
            except StorageError as exc:
                return exc
            return None

        with ThreadPoolExecutor(DELETE_CONCURRENCY) as pool:
            failures = [error for error in pool.map(attempt, keys) if error]
        if failures:
            raise StorageError(
                f"Could not delete {len(failures)} of {len(keys)} keys. "
                f"First failure: {failures[0].message}"
            ) from failures[0]

    def _ensure_bucket(self) -> None:
        try:
            self._call("check", self._bucket, lambda s3: s3.head_bucket(Bucket=self._bucket))
            return
        except StorageError as exc:
            if _error_code(exc.__cause__) not in _MISSING_BUCKET:
                raise
        try:
            self._call("create", self._bucket, lambda s3: s3.create_bucket(Bucket=self._bucket))
        except StorageError as exc:
            code = _error_code(exc.__cause__)
            if code != "BucketAlreadyOwnedByYou":  # another process created it just now
                raise ConfigError(
                    f"Bucket '{self._bucket}' does not exist and could not be created ({code}). "
                    "Create it by hand with your storage provider."
                ) from exc

    def _call[T](self, operation: str, target: str, request: Callable[[Any], T]) -> T:
        from botocore.exceptions import BotoCoreError, ClientError

        s3 = self._s3()
        try:
            return request(s3)
        except (BotoCoreError, ClientError) as exc:
            # The exception's own text stays out: it can quote the endpoint or a key id.
            kind = ObjectTooLargeError if operation == "put" and _too_large(exc) else StorageError
            raise kind(f"Storage {operation} of '{target}' failed ({_error_code(exc)})") from exc

    def _s3(self) -> Any:
        with self._building:  # threads asking at once get the same client
            if self._client is None:
                self._client = self._build_client()
            return self._client

    def _build_client(self) -> Any:
        settings = self._settings
        values = {
            "STORAGE_ENDPOINT": settings.storage_endpoint,
            "STORAGE_ACCESS_KEY": settings.storage_access_key.get_secret_value(),
            "STORAGE_SECRET_KEY": settings.storage_secret_key.get_secret_value(),
            "STORAGE_BUCKET": settings.storage_bucket,
            "STORAGE_REGION": settings.storage_region,
        }
        values = {name: value.strip() for name, value in values.items()}
        if missing := [name for name, value in values.items() if not value]:
            raise ConfigError(f"File storage needs these settings in .env: {', '.join(missing)}")

        import boto3.session
        import botocore.session
        from botocore.config import Config

        # The developer's AWS profile and files are never read: only these settings count.
        isolated = botocore.session.Session(
            session_vars={
                "profile": (None, None, None, None),
                "config_file": (None, None, os.devnull, None),
                "credentials_file": (None, None, os.devnull, None),
            }
        )
        config = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 3, "mode": "standard"},
            # Newer boto3 adds checksum headers that some S3-compatible services reject.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
        try:
            return boto3.session.Session(botocore_session=isolated).client(
                "s3",
                endpoint_url=values["STORAGE_ENDPOINT"],
                aws_access_key_id=values["STORAGE_ACCESS_KEY"],
                aws_secret_access_key=values["STORAGE_SECRET_KEY"],
                region_name=values["STORAGE_REGION"],
                config=config,
            )
        except ValueError:  # its text quotes the value, which may hold a password
            raise ConfigError("STORAGE_ENDPOINT or STORAGE_REGION is not a usable value") from None
