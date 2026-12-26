"""Hand the writing of a script to a coding agent that watches a GitHub repository.

A request is a file in the repository and an issue that names it. The agent answers with a pull
request that adds the script, or says why there is none and closes the issue. GitHub keeps the
state: a caller stores only the issue's number. What comes back is untrusted, like any model's.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from lynxlib.core.errors import LynxError
from lynxlib.fetch import AsyncFetcher, FetchError, Response, read_json

API = "https://api.github.com"
MAX_SCRIPT_BYTES = 200_000
REPORTS = "results"  # the folder of `report`: results/<issue>/<commit>.md
_BODY = """\
Read `{request}` and do what it says.

Answer with one pull request that adds or replaces only `{script}`. Put this issue's number in its
title, with the # sign. If there can be no script, comment here why and close this issue."""


class HandoffError(LynxError):
    """GitHub refused or could not be reached. It says nothing about any request."""

    code = "handoff"


@dataclass(frozen=True)
class Pull:
    number: int
    head: str  # the last commit
    merged: bool
    closed: bool  # merged ones too
    text: str  # title and description


@dataclass(frozen=True)
class Answer:
    """`waiting`: nothing yet. `proposed`: a pull request that is not merged, when only merged ones
    count. `ready`: `source` is the script. `refused`: no script, `note` says why."""

    state: Literal["waiting", "proposed", "ready", "refused"]
    title: str = ""
    asked_at: datetime | None = None
    note: str = ""
    source: str = ""
    pull: Pull | None = None


class ScriptRepo:
    """`repo` is "owner/name". Keep it private: in a public one, any stranger can file a request.
    `token` may read and write its contents, issues and pull requests, and needs nothing else.
    `http` must not retry, or a request whose reply got lost is filed twice."""

    def __init__(self, http: AsyncFetcher, repo: str, token: str) -> None:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise HandoffError("the repository must be given as owner/name")
        self._http = http
        self._repo = repo
        self._headers = {"Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28"}

    async def _call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: dict[str, Any] | None = None,
        accept: str = "application/vnd.github+json",
        allow: tuple[int, ...] = (),
    ) -> Response | None:
        """The reply, or None for a status in `allow`."""
        try:
            return await self._http.request(
                method,
                f"{API}/repos/{self._repo}/{path}",
                params=params,
                json=body,
                headers=self._headers | {"Accept": accept},
            )
        except FetchError as exc:
            if exc.status in allow:
                return None
            said = f"answered {exc.status}" if exc.status else "could not be reached"
            raise HandoffError(f"GitHub {said} to {method} {path.partition('?')[0]}") from exc

    async def _json(self, method: str, path: str, **options: Any) -> Any:
        reply = await self._call(method, path, **options)
        assert reply is not None  # only `allow` gives None
        return read_json(reply)

    async def ask(self, title: str, request: str, text: str, script: str) -> int:
        """File a request: `text` is stored at the path `request`, and the answer is to be a file at
        `script`. Returns the issue's number; that of an open issue with this title, if any."""
        params = {"state": "open", "per_page": 100}
        for issue in await self._json("GET", "issues", params=params):
            if issue["title"] == title and "pull_request" not in issue:
                return int(issue["number"])
        content = base64.b64encode(text.encode()).decode()
        stored = {"message": f"Request: {title}", "content": content}
        await self._call("PUT", f"contents/{request}", body=stored)
        body = _BODY.format(request=request, script=script)
        issue = await self._json("POST", "issues", body={"title": title, "body": body})
        return int(issue["number"])

    async def pulls(self) -> list[Pull]:
        """The repository's own pull requests, newest first."""
        # shortcut: the newest 100; read more pages once that many answers can be open at a time
        params = {"state": "all", "sort": "created", "direction": "desc", "per_page": 100}
        return [
            Pull(
                number=p["number"],
                head=p["head"]["sha"],
                merged=bool(p["merged_at"]),
                closed=p["state"] == "closed",
                text=f"{p['title']}\n{p['body'] or ''}",
            )
            for p in await self._json("GET", "pulls", params=params)
            # not one from a fork, which anybody may open
            if ((p["head"].get("repo") or {}).get("full_name") or "").lower() == self._repo.lower()
        ]

    async def answer(
        self, issue: int, pulls: list[Pull], script: str, *, merged_only: bool
    ) -> Answer:
        """What came of a request. With `merged_only` a person has to merge a script first."""
        pull = next((p for p in pulls if re.search(rf"#{issue}\b", p.text)), None)
        if pull and merged_only and not pull.closed:
            return Answer("proposed", pull=pull)
        asked = await self._json("GET", f"issues/{issue}")
        title, asked_at = asked["title"], datetime.fromisoformat(asked["created_at"])
        if pull is None:
            if asked["state"] == "open":
                return Answer("waiting", title, asked_at)
            comments = await self._json("GET", f"issues/{issue}/comments", params={"per_page": 100})
            said = str(comments[-1]["body"]) if comments else "the issue was closed without a word"
            return Answer("refused", title, asked_at, note=said)
        if pull.closed and not pull.merged:
            note = f"pull request #{pull.number} was closed without merging"
            return Answer("refused", title, asked_at, note=note, pull=pull)
        found = await self._call(
            "GET",
            f"contents/{script}",
            params={"ref": pull.head},
            accept="application/vnd.github.raw+json",
            allow=(404,),
        )
        if found is None or len(found.content) > MAX_SCRIPT_BYTES:
            note = f"pull request #{pull.number} has no usable {script}"
            return Answer("refused", title, asked_at, note=note, pull=pull)
        source = found.content.decode("utf-8", errors="replace")
        return Answer("ready", title, asked_at, source=source, pull=pull)

    async def reports(self, issue: int) -> set[str]:
        """The commits of a request's pull request that have a report."""
        found = await self._call("GET", f"contents/{REPORTS}/{issue}", allow=(404,))
        return {f["name"].removesuffix(".md") for f in read_json(found)} if found else set()

    async def report(self, issue: int, pull: Pull, text: str) -> None:
        """Say how the script at the pull request's last commit did, in a file on the default
        branch: an agent that has only git can wait for it, and push a better script."""
        content = base64.b64encode(text.encode()).decode()
        stored = {"message": f"Report on #{issue}", "content": content}
        await self._call("PUT", f"contents/{REPORTS}/{issue}/{pull.head}.md", body=stored)

    async def finish(self, issue: int, pull: Pull | None, said: str, *, accept: bool) -> None:
        """Say how it ended and close the issue; merge its pull request, or close that too."""
        await self._call("POST", f"issues/{issue}/comments", body={"body": said})
        if pull and not pull.closed:
            if accept:
                # Only what was tried. One that can't be merged, such as a draft, stays open.
                body = {"sha": pull.head, "merge_method": "squash"}
                await self._call(
                    "PUT", f"pulls/{pull.number}/merge", body=body, allow=(405, 409, 422)
                )
            else:
                await self._call("PATCH", f"pulls/{pull.number}", body={"state": "closed"})
        reason = "completed" if accept else "not_planned"
        await self._call(
            "PATCH", f"issues/{issue}", body={"state": "closed", "state_reason": reason}
        )
