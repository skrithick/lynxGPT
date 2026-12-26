"""A GitHub repository in memory, as far as `ScriptRepo` uses one."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx

from lynxlib.fetch import AsyncFetcher, FetchSettings

REPO = "acme/scripts"


class FakeGitHub:
    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.pulls: dict[int, dict[str, Any]] = {}
        self.files: dict[str, str] = {}  # stored by us
        self.scripts: dict[tuple[str, str], str] = {}  # (commit, path) -> what an agent wrote
        self.comments: dict[int, list[str]] = {}
        self.created_at = "2026-12-23T05:00:00Z"
        self.down: int | None = None  # a status that everything gets

    def http(self) -> AsyncFetcher:
        return AsyncFetcher(
            FetchSettings(fetch_retries=0), delay_s=0, transport=httpx.MockTransport(self._handle)
        )

    def pull(
        self, issue: int, path: str, script: str | None, *, repo: str = REPO, **changes: Any
    ) -> int:
        """An agent's pull request for an issue; without `script`, one that lacks the file."""
        number = len(self.issues) + len(self.pulls) + 1
        head = {"sha": f"c{number}", "repo": {"full_name": repo}}
        self.pulls[number] = {
            "number": number,
            "title": f"A script (#{issue})",
            "body": None,
            "state": "open",
            "merged_at": None,
            "head": head,
        } | changes
        if script is not None:
            self.scripts[f"c{number}", path] = script
        return number

    def push(self, number: int, path: str, script: str) -> str:
        """Another commit on a pull request."""
        head = self.pulls[number]["head"]
        head["sha"] += "x"
        self.scripts[head["sha"], path] = script
        return str(head["sha"])

    def merge(self, number: int) -> None:
        self.pulls[number] |= {"state": "closed", "merged_at": self.created_at}

    def _handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer secret"
        if self.down:
            return httpx.Response(self.down)
        prefix = f"/repos/{REPO}/"
        assert req.url.host == "api.github.com"
        assert req.url.path.startswith(prefix)
        kind, _, rest = req.url.path.removeprefix(prefix).partition("/")
        body = json.loads(req.content) if req.content else {}
        number = int(rest.split("/")[0]) if kind != "contents" and rest else 0
        match req.method, kind, rest.partition("/")[2]:
            case "PUT", "contents", _:
                self.files[rest] = base64.b64decode(body["content"]).decode()
                return httpx.Response(201, json={})
            case "GET", "contents", _ if "ref" not in req.url.params:
                names = [f.rpartition("/")[2] for f in self.files if f.startswith(f"{rest}/")]
                found = [{"name": n} for n in names]
                return httpx.Response(200, json=found) if found else httpx.Response(404)
            case "GET", "contents", _:
                script = self.scripts.get((req.url.params["ref"], rest))
                return httpx.Response(404) if script is None else httpx.Response(200, text=script)
            case "GET", "issues", "" if not number:
                found = [i for i in self.issues.values() if i["state"] == "open"]
                return httpx.Response(200, json=found)
            case "POST", "issues", "":
                number = len(self.issues) + len(self.pulls) + 1
                self.issues[number] = body | {
                    "number": number,
                    "state": "open",
                    "created_at": self.created_at,
                }
                return httpx.Response(201, json=self.issues[number])
            case "GET", "issues", "":
                return httpx.Response(200, json=self.issues[number])
            case "PATCH", "issues", "":
                self.issues[number] |= body
            case "GET", "issues", "comments":
                said = [{"body": text} for text in self.comments.get(number, [])]
                return httpx.Response(200, json=said)
            case "POST", "issues", "comments":
                self.comments.setdefault(number, []).append(body["body"])
            case "GET", "pulls", "":
                return httpx.Response(200, json=list(self.pulls.values())[::-1])
            case "PATCH", "pulls", "":
                self.pulls[number] |= body
            case "PUT", "pulls", "merge":
                if self.pulls[number].get("draft"):
                    return httpx.Response(405)
                assert body["sha"] == self.pulls[number]["head"]["sha"]
                self.merge(number)
            case other:
                raise AssertionError(other)
        return httpx.Response(200, json={})
