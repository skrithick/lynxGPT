"""File storage: a fake S3 client for behaviour, and a loopback server for the real one."""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ResponseStreamingError

from lynxlib.core.errors import ConfigError, LynxError
from lynxlib.storage import FileStore, ObjectTooLargeError, StorageError, StorageSettings


def settings(**over: Any) -> StorageSettings:
    values = {
        "storage_endpoint": "http://127.0.0.1:9/storage/v1/s3",
        "storage_access_key": "the-access-key",
        "storage_secret_key": "the-secret-key",
        "storage_bucket": "files",
    }
    return StorageSettings(_env_file=None, **values | over)


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": ""}}, "op")


class FakeS3:
    def __init__(
        self,
        pages: list[dict[str, Any]] | None = None,
        head_error: Exception | None = None,
        create_error: Exception | None = None,
        failing: dict[str, Exception] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.pages = pages or [{"Contents": []}]
        self.head_error, self.create_error = head_error, create_error
        self.failing = failing or {}  # method name or object key -> what it raises

    def _call(self, name: str, kw: dict[str, Any]) -> None:
        self.calls.append((name, kw))
        if error := self.failing.get(kw.get("Key", name)) or self.failing.get(name):
            raise error

    def head_bucket(self, **kw: Any) -> None:
        if self.head_error:
            raise self.head_error

    def create_bucket(self, **kw: Any) -> None:
        self._call("create_bucket", kw)
        if self.create_error:
            raise self.create_error

    def put_object(self, **kw: Any) -> None:
        self._call("put_object", kw)

    def get_paginator(self, name: str) -> FakeS3:
        assert name == "list_objects_v2"
        return self

    def paginate(self, **kw: Any) -> Iterator[dict[str, Any]]:
        self._call("paginate", kw)
        yield from self.pages

    def delete_object(self, **kw: Any) -> None:
        self._call("delete_object", kw)


def store(s3: FakeS3) -> FileStore:
    return FileStore(settings(), client=s3)


# --- what is sent ---------------------------------------------------------------------------------


async def test_put_sets_bytes_and_a_content_type_from_the_extension() -> None:
    s3 = FakeS3()
    await store(s3).put("pages/a.pdf", b"%PDF")
    await store(s3).put("pages/a.html", "<p>\u00e9</p>")
    await store(s3).put("pages/a.bin", b"x")
    await store(s3).put("pages/a.pdf", b"x", content_type="text/plain")
    pdf, html, other, chosen = [kw for _, kw in s3.calls]
    assert pdf == {
        "Bucket": "files",
        "Key": "pages/a.pdf",
        "Body": b"%PDF",
        "ContentType": "application/pdf",
    }
    assert html["Body"] == "<p>\u00e9</p>".encode()
    assert html["ContentType"] == "text/html; charset=utf-8"
    assert other["ContentType"] == "application/octet-stream"
    assert chosen["ContentType"] == "text/plain"


async def test_list_keys_across_pages() -> None:
    s3 = FakeS3(pages=[{"Contents": [{"Key": "a"}]}, {}, {"Contents": [{"Key": "b"}]}])
    assert await store(s3).list_keys() == ["a", "b"]


async def test_list_keys_passes_the_prefix() -> None:
    s3 = FakeS3()
    await store(s3).list_keys("pages/")
    await store(s3).list_keys()
    assert [kw for _, kw in s3.calls] == [
        {"Bucket": "files", "Prefix": "pages/"},
        {"Bucket": "files", "Prefix": ""},
    ]


async def test_delete_deletes_each_object() -> None:
    s3 = FakeS3()
    await store(s3).delete(f"k{i}" for i in range(25))
    assert sorted(kw["Key"] for _, kw in s3.calls) == sorted(f"k{i}" for i in range(25))
    assert {name for name, _ in s3.calls} == {"delete_object"}  # no batch DeleteObjects


async def test_delete_runs_eight_at_a_time() -> None:
    together = threading.Barrier(8, timeout=5)
    lock = threading.Lock()
    running = most = 0

    class Slow(FakeS3):
        def delete_object(self, **kw: Any) -> None:
            nonlocal running, most
            with lock:
                running += 1
                most = max(most, running)
            together.wait()  # only passes if eight are in flight
            with lock:
                running -= 1

    await store(Slow()).delete(f"k{i}" for i in range(16))
    assert most == 8


async def test_deleting_nothing_makes_no_request() -> None:
    s3 = FakeS3()
    await store(s3).delete([])
    assert s3.calls == []
    await FileStore(StorageSettings(_env_file=None)).delete(iter(()))  # not even configured


# --- failures -------------------------------------------------------------------------------------


async def test_delete_tries_every_key_then_reports_the_failures() -> None:
    s3 = FakeS3(failing={"k1": client_error("AccessDenied"), "k3": client_error("SlowDown")})
    with pytest.raises(StorageError) as caught:
        await store(s3).delete([f"k{i}" for i in range(20)])
    assert len(s3.calls) == 20
    message = caught.value.message
    assert "2 of 20" in message
    assert "k1" in message
    assert "AccessDenied" in message


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (client_error("InvalidAccessKeyId"), "InvalidAccessKeyId"),
        (client_error("SignatureDoesNotMatch"), "SignatureDoesNotMatch"),
        (EndpointConnectionError(endpoint_url="http://127.0.0.1:9"), "EndpointConnectionError"),
    ],
)
async def test_a_failed_call_is_one_library_error(error: Exception, code: str) -> None:
    s3 = FakeS3(failing={"put_object": error, "paginate": error})
    for call, operation, target in (
        (lambda: store(s3).put("a.html", "x"), "put", "a.html"),
        (lambda: store(s3).list_keys(), "list", "files"),
    ):
        with pytest.raises(StorageError) as caught:
            await call()
        exc = caught.value
        assert isinstance(exc, LynxError)
        assert (exc.code, exc.http_status) == ("storage", 502)
        assert exc.__cause__ is error
        assert all(part in exc.message for part in (operation, target, code))
        assert "the-secret-key" not in exc.message
        assert "the-access-key" not in exc.message


def too_large(code: str, status: int) -> ClientError:
    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"
    )


@pytest.mark.parametrize(
    "error", [too_large("EntityTooLarge", 400), too_large("413", 413), too_large("Other", 413)]
)
async def test_an_object_too_large_to_put_has_its_own_error(error: ClientError) -> None:
    with pytest.raises(ObjectTooLargeError) as caught:
        await store(FakeS3(failing={"put_object": error})).put("a.pdf", b"x")
    assert isinstance(caught.value, StorageError)
    assert (caught.value.code, caught.value.http_status) == ("storage", 502)
    assert caught.value.__cause__ is error


async def test_only_a_put_is_too_large() -> None:
    s3 = FakeS3(failing={"paginate": too_large("EntityTooLarge", 413)})
    with pytest.raises(StorageError) as caught:
        await store(s3).list_keys()
    assert type(caught.value) is StorageError


# --- the bucket -----------------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["404", "NoSuchBucket", "NotFound"])
async def test_ensure_bucket_creates_when_missing(code: str) -> None:
    s3 = FakeS3(head_error=client_error(code))
    await store(s3).ensure_bucket()
    assert s3.calls == [("create_bucket", {"Bucket": "files"})]


async def test_ensure_bucket_noop_when_present() -> None:
    s3 = FakeS3()
    await store(s3).ensure_bucket()
    assert s3.calls == []


async def test_ensure_bucket_accepts_one_created_meanwhile() -> None:
    s3 = FakeS3(
        head_error=client_error("404"), create_error=client_error("BucketAlreadyOwnedByYou")
    )
    await store(s3).ensure_bucket()


@pytest.mark.parametrize(
    "error",
    [client_error("AccessDenied"), EndpointConnectionError(endpoint_url="http://127.0.0.1:9")],
)
async def test_ensure_bucket_gives_actionable_error(error: Exception) -> None:
    s3 = FakeS3(head_error=client_error("404"), create_error=error)
    with pytest.raises(ConfigError, match=r"'files'.*by hand"):
        await store(s3).ensure_bucket()


async def test_other_head_errors_propagate() -> None:
    s3 = FakeS3(head_error=client_error("403"))
    with pytest.raises(StorageError, match="403"):
        await store(s3).ensure_bucket()
    assert s3.calls == []


# --- settings and the real client -----------------------------------------------------------------


async def test_missing_settings_are_named() -> None:
    files = FileStore(StorageSettings(_env_file=None, storage_endpoint="https://s3.example.org"))
    with pytest.raises(ConfigError) as caught:
        await files.list_keys()
    message = caught.value.message
    for name in ("STORAGE_ACCESS_KEY", "STORAGE_SECRET_KEY", "STORAGE_BUCKET"):
        assert name in message
    assert "STORAGE_ENDPOINT" not in message
    assert "s3.example.org" not in message


async def test_blank_settings_count_as_missing() -> None:
    blank = settings(
        storage_endpoint=" ",
        storage_access_key="",
        storage_secret_key="  ",
        storage_bucket="\t",
        storage_region="",
    )
    with pytest.raises(ConfigError) as caught:
        await FileStore(blank).put("a", b"")
    for name in ("ENDPOINT", "ACCESS_KEY", "SECRET_KEY", "BUCKET", "REGION"):
        assert f"STORAGE_{name}" in caught.value.message


async def test_an_unusable_endpoint_is_a_config_error() -> None:
    files = FileStore(settings(storage_endpoint="user:hunter2 nowhere"))
    with pytest.raises(ConfigError, match="STORAGE_ENDPOINT") as caught:
        await files.list_keys()
    assert "hunter2" not in caught.value.message


async def test_the_client_is_built_once(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[FakeS3] = []

    def slow_client(self: object, *args: Any, **kwargs: Any) -> FakeS3:
        time.sleep(0.05)  # long enough for the other threads to arrive
        built.append(FakeS3())
        return built[-1]

    monkeypatch.setattr(boto3.session.Session, "client", slow_client)
    files = FileStore(settings())
    await asyncio.gather(*(files.put(f"k{i}", b"x") for i in range(4)))
    assert len(built) == 1
    assert len(built[0].calls) == 4


class _Handler(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, dict[str, str], bytes]]
    status = 200
    reply = b""

    def do_PUT(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.seen.append((self.command, self.path, headers, body))
        self.send_response(self.status)
        self.send_header("Content-Length", str(len(self.reply)))
        self.end_headers()
        self.wfile.write(self.reply)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, type[_Handler]]]:
    for name in ("NO_PROXY", "no_proxy"):  # on Linux an existing lowercase one wins
        monkeypatch.setenv(name, "127.0.0.1")
    handler = type("Handler", (_Handler,), {"seen": []})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,))
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}/s3", handler
    httpd.shutdown()
    thread.join()
    httpd.server_close()


async def test_the_real_client_uses_only_the_given_settings(
    server: tuple[str, type[_Handler]], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {
        "AWS_PROFILE": "no-such-profile",
        "AWS_ACCESS_KEY_ID": "from-the-environment",
        "AWS_SECRET_ACCESS_KEY": "from-the-environment",
        "AWS_SESSION_TOKEN": "from-the-environment",
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
    }.items():
        monkeypatch.setenv(name, value)
    url, handler = server
    await FileStore(settings(storage_endpoint=url, storage_region="eu-west-1")).put(
        "d/a.pdf", b"%P"
    )
    ((method, path, headers, body),) = handler.seen
    assert (method, path, body) == ("PUT", "/s3/files/d/a.pdf", b"%P")  # path-style, no checksum
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=the-access-key/")
    assert "/eu-west-1/s3/" in headers["authorization"]
    assert "x-amz-security-token" not in headers
    assert not [h for h in headers if h.startswith(("x-amz-checksum", "x-amz-sdk-checksum"))]


async def test_a_rejected_key_is_a_storage_error(server: tuple[str, type[_Handler]]) -> None:
    url, handler = server
    handler.status = 403
    handler.reply = b"<Error><Code>InvalidAccessKeyId</Code><Message>no</Message></Error>"
    with pytest.raises(StorageError, match="InvalidAccessKeyId"):
        await FileStore(settings(storage_endpoint=url)).put("a", b"x")


@pytest.mark.parametrize("module", ["lynxlib.storage", "lynxlib.deps"])
def test_importing_does_not_load_boto3(module: str) -> None:
    check = f"import sys, {module}; sys.exit(bool({{'boto3', 'botocore'}} & set(sys.modules)))"
    assert subprocess.run([sys.executable, "-c", check], check=False).returncode == 0


# --- reading back ---------------------------------------------------------------------------------


class FakeBucket(FakeS3):
    """Keeps what is put, and answers for a missing key as S3 does."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.objects: dict[str, bytes] = {}

    def put_object(self, **kw: Any) -> None:
        super().put_object(**kw)
        self.objects[kw["Key"]] = kw["Body"]

    def get_object(self, **kw: Any) -> dict[str, Any]:
        self._call("get_object", kw)
        if kw["Key"] not in self.objects:
            raise client_error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[kw["Key"]])}


async def test_get_returns_what_put_stored() -> None:
    files = store(FakeBucket())
    await files.put("pages/a.html", "<p>\u00e9</p>")
    await files.put("pages/empty", b"")
    assert await files.get("pages/a.html") == "<p>\u00e9</p>".encode()
    assert await files.get("pages/empty") == b""


async def test_get_of_a_missing_object_is_none() -> None:
    assert await store(FakeBucket()).get("nothing") is None


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (client_error("AccessDenied"), "AccessDenied"),
        (client_error("NoSuchBucket"), "NoSuchBucket"),
        (client_error("404"), "404"),  # a wrong endpoint, not a missing object
        (EndpointConnectionError(endpoint_url="http://127.0.0.1:9"), "EndpointConnectionError"),
    ],
)
async def test_a_failed_get_is_a_storage_error(error: Exception, code: str) -> None:
    with pytest.raises(StorageError) as caught:
        await store(FakeBucket(failing={"get_object": error})).get("a.html")
    assert caught.value.__cause__ is error
    assert all(part in caught.value.message for part in ("get", "a.html", code))


async def test_a_download_is_closed_when_reading_it_fails() -> None:
    class Broken(io.BytesIO):
        def read(self, *args: Any) -> bytes:
            raise ResponseStreamingError(error="reset")

    body = Broken()

    class Cut(FakeS3):
        def get_object(self, **kw: Any) -> dict[str, Any]:
            return {"Body": body}

    with pytest.raises(StorageError, match="ResponseStreamingError"):
        await store(Cut()).get("a")
    assert body.closed


async def test_the_real_client_reads_an_object_and_knows_a_missing_one(
    server: tuple[str, type[_Handler]],
) -> None:
    url, handler = server

    def do_get(self: _Handler) -> None:
        found = self.path.endswith("/there")
        reply = b"%PDF" if found else b"<Error><Code>NoSuchKey</Code><Message>no</Message></Error>"
        self.send_response(200 if found else 404)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    handler.do_GET = do_get  # type: ignore[attr-defined]
    files = FileStore(settings(storage_endpoint=url))
    assert await files.get("there") == b"%PDF"
    assert await files.get("gone") is None
