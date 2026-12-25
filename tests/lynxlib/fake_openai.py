"""Loopback stand-in for an OpenAI-compatible endpoint, shaped like Gemini's.

The real `openai` client talks to it. As Gemini does, it wants each tool call's thought signature
sent back (400 otherwise), returns no usage for embeddings and puts error bodies in a list.
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

CUT = object()  # in a stream script: drop the connection here


@dataclass
class Request:
    api_key: str
    path: str
    body: dict[str, Any]
    headers: dict[str, str]


@dataclass
class Reply:
    status: int
    payload: Any  # a JSON body, or a list of SSE chunks when the request asked for a stream
    headers: Mapping[str, str]
    delay_s: float = 0.0  # answer this late, or not at all if the server closes first


def error(status: int, message: str, headers: Mapping[str, str] | None = None) -> Reply:
    body = [{"error": {"code": status, "message": message, "status": "ERROR"}}]
    return Reply(status, body, headers or {})


@dataclass
class Page:
    """A body sent as it is, whatever was asked: a proxy's page, or a wrong base URL."""

    text: str
    content_type: str


def page(text: str, content_type: str = "text/html") -> Reply:
    return Reply(200, Page(text, content_type), {})


def signature(value: str) -> dict[str, Any]:
    return {"google": {"thought_signature": value}}


def call(call_id: str, name: str, arguments: str, sig: str = "sig") -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
        "extra_content": signature(sig),
    }


def completion(
    content: str | None = "ok",
    tool_calls: list[dict[str, Any]] | None = None,
    usage: bool = True,
) -> Reply:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    body: dict[str, Any] = {
        "object": "chat.completion",
        "model": "fake-model",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
    }
    if usage:
        body["usage"] = {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}
    return Reply(200, body, {})


def chunk(content: str | None = None, *tool_calls: dict[str, Any]) -> dict[str, Any]:
    delta: dict[str, Any] = {}
    if content is not None:
        delta["content"] = content
    if tool_calls:
        delta["tool_calls"] = list(tool_calls)
    return {"model": "fake-model", "choices": [{"index": 0, "delta": delta}]}


def usage_chunk() -> dict[str, Any]:
    usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
    return {"model": "fake-model", "choices": [], "usage": usage}


def stream(*chunks: Any) -> Reply:
    return Reply(200, list(chunks), {})


def embeddings(*vectors: list[float], tokens: int = 7) -> Reply:
    """Voyage's reply to a request for base64."""
    data = [
        {
            "object": "embedding",
            "index": i,
            "embedding": base64.b64encode(struct.pack(f"<{len(v)}f", *v)).decode(),
        }
        for i, v in enumerate(vectors)
    ]
    body = {"object": "list", "model": "m", "data": data, "usage": {"total_tokens": tokens}}
    return Reply(200, body, {})


def _unsigned_call(body: dict[str, Any]) -> bool:
    """Whether a turn's first tool call lacks its signature; parallel calls after it have none."""
    return any(
        not message["tool_calls"][0].get("extra_content", {}).get("google", {})
        for message in body.get("messages", [])
        if message.get("tool_calls")
    )


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A client that hangs up early, as one closing a stream does, is part of the script.
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


class FakeOpenAI:
    def __init__(self) -> None:
        self.requests: list[Request] = []
        self.replies: deque[Reply] = deque()
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.httpd = _Server(("127.0.0.1", 0), _handler(self))
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1/"
        self._thread = threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True)

    def push(self, *replies: Reply) -> None:
        self.replies.extend(replies)

    def keys_used(self) -> list[str]:
        return [r.api_key for r in self.requests]

    def bodies(self) -> list[dict[str, Any]]:
        return [r.body for r in self.requests]

    def __enter__(self) -> FakeOpenAI:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stopping.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def _handler(fake: FakeOpenAI) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _json(self, reply: Reply) -> None:
            data = json.dumps(reply.payload).encode()
            self.send_response(reply.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for name, value in reply.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def _page(self, body: Page) -> None:
            data = body.text.encode()
            self.send_response(200)
            self.send_header("Content-Type", body.content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _events(self, chunks: list[Any]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            if CUT in chunks:  # promise more than is sent, so the close is seen as a failure
                self.send_header("Content-Length", "1000000")
            self.end_headers()
            for item in chunks:
                if item is CUT:
                    return
                self.wfile.write(f"data: {json.dumps(item)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            key = self.headers.get("Authorization", "").removeprefix("Bearer ")
            headers = {k.lower(): v for k, v in self.headers.items()}
            with fake.lock:
                fake.requests.append(Request(key, self.path, body, headers))
                if _unsigned_call(body):
                    reply = error(400, "Function call is missing a thought_signature")
                elif fake.replies:
                    reply = fake.replies.popleft()
                else:
                    reply = error(418, "no reply was scripted for this request")
            if reply.delay_s and fake.stopping.wait(reply.delay_s):
                return
            if isinstance(reply.payload, Page):
                self._page(reply.payload)
            elif reply.status == 200 and body.get("stream"):
                self._events(reply.payload)
            else:
                self._json(reply)

    return Handler
