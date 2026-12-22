import json
import re
from contextlib import ExitStack
from typing import Any, Self
from unittest.mock import patch
from urllib.parse import unquote

import httpx

from tests._merge_request_detail import open_merge_request

PATH = "group/proj"
PROJECT_ID = 42
TOKEN = "glpat-fixture"
BOT = "factory-bot"
COLLEAGUE = "colleague"
ITEM_ROUTE = re.compile(r"projects/(?P<project>[^/]+)/(?P<kind>issues|merge_requests)/(?P<iid>\d+)")
MR_IID = 7
THREAD_ROUTE = re.compile(rf"projects/{PROJECT_ID}/merge_requests/{MR_IID}/discussions(?:/(?P<thread>\w+))?")
HEAD_SHA = "a" * 40
DIFF_FILE = "src/pkg/mod.py"


def web_url(kind: str, iid: int | str) -> str:
    return f"https://gitlab.com/{PATH}/-/{kind}/{iid}"


class FakeGitLab:
    """The GitLab REST API as the transport sees it: answers reads, records and answers writes."""

    def __init__(self, *, author: str = BOT, login: str = BOT) -> None:
        self.author = author
        self.login = login
        self.write_status = 200
        self.requests: list[httpx.Request] = []
        self.notes = 0
        self.stack = ExitStack()

    def __enter__(self) -> Self:
        self.stack.enter_context(patch.object(httpx.HTTPTransport, "handle_request", self._transport))
        return self

    def __exit__(self, *exc: object) -> None:
        self.stack.close()

    @property
    def writes(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.method != "GET"]

    @staticmethod
    def payload(request: httpx.Request) -> dict[str, object]:
        try:
            return json.loads(request.read()) if request.read() else {}
        except ValueError:
            return {}

    def _transport(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = request.url.raw_path.decode().split("?", 1)[0].removeprefix("/api/v4/")
        body = self._answer(request.method, route, self.payload(request) if request.method != "GET" else {})
        if request.method == "DELETE":
            return httpx.Response(204, request=request)
        status = self.write_status if request.method != "GET" else 200
        return httpx.Response(status, json=body, request=request)

    def _answer(self, method: str, route: str, payload: dict[str, object]) -> Any:
        item = ITEM_ROUTE.fullmatch(route)
        if route == "user":
            return {"username": self.login}
        if route in {f"projects/{PROJECT_ID}", f"projects/{PATH.replace('/', '%2F')}"}:
            return {"id": PROJECT_ID, "path_with_namespace": PATH, "path": PATH.rpartition("/")[2]}
        if method == "GET" and route.startswith("projects/") and "/" not in route.removeprefix("projects/"):
            project = unquote(route.removeprefix("projects/"))
            return {"id": PROJECT_ID, "path_with_namespace": project, "path": project.rpartition("/")[2]}
        if item:
            return self._item(item["kind"], int(item["iid"])) | (payload if method == "PUT" else {})
        return self._created(method, route, payload)

    def _created(self, method: str, route: str, payload: dict[str, object]) -> dict[str, object]:
        if method == "POST" and route.endswith("/discussions"):
            return {"id": "d1", "notes": [{"id": 777}], "project_id": PROJECT_ID}
        if method == "POST" and route.endswith("/notes"):
            self.notes += 1
            return {"id": 900 + self.notes, "body": payload.get("body"), "project_id": PROJECT_ID}
        if method == "POST" and route.endswith("/issues"):
            return {
                "iid": 11,
                "web_url": web_url("issues", 11),
                "project_id": PROJECT_ID,
                "labels": payload.get("labels"),
            }
        return {"project_id": PROJECT_ID}

    def _item(self, kind: str, iid: int) -> dict[str, object]:
        return {
            "iid": iid,
            "project_id": PROJECT_ID,
            "web_url": web_url(kind, iid),
            "author": {"username": self.author},
            "assignees": [],
        }


class FakeReviewedMergeRequest(FakeGitLab):
    """A merge request under review: what a thread, issue or label write stores is what the next read returns."""

    def __init__(self, *, diff: str = "", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.diff = diff
        self.threads: list[dict[str, Any]] = []
        self.issues: dict[int, dict[str, Any]] = {}
        self.lose_write_responses = False

    def _transport(self, request: httpx.Request) -> httpx.Response:
        response = super()._transport(request)
        if self.lose_write_responses and request.method != "GET":
            message = "the response was lost after the write landed"
            raise httpx.ReadTimeout(message, request=request)
        return response

    def _answer(self, method: str, route: str, payload: dict[str, object]) -> Any:
        if thread_route := THREAD_ROUTE.fullmatch(route):
            return self._thread(method, thread_route["thread"], payload)
        if route == f"projects/{PROJECT_ID}/merge_requests/{MR_IID}/changes":
            return {"changes": [{"old_path": DIFF_FILE, "new_path": DIFF_FILE, "diff": self.diff}]}
        if route == f"projects/{PROJECT_ID}/issues":
            return self._issues(method, payload)
        item = ITEM_ROUTE.fullmatch(route)
        if item and item["kind"] == "issues" and method == "PUT" and int(item["iid"]) in self.issues:
            return self._edit_issue(self.issues[int(item["iid"])], payload)
        return super()._answer(method, route, payload)

    def _item(self, kind: str, iid: int) -> dict[str, object]:
        if kind == "issues" and iid in self.issues:
            return self.issues[iid]
        if kind == "merge_requests":
            refs = {"base_sha": "b" * 40, "start_sha": "b" * 40, "head_sha": HEAD_SHA}
            return open_merge_request(**super()._item(kind, iid), sha=HEAD_SHA, diff_refs=refs)
        return super()._item(kind, iid)

    def _thread(self, method: str, thread_id: str | None, payload: dict[str, object]) -> Any:
        if method == "GET":
            return self.threads
        if method == "POST":
            note = {"id": 5000 + len(self.threads), "body": payload["body"], "type": "DiffNote", "resolved": False}
            thread = {"id": f"{len(self.threads):040x}", "individual_note": False, "resolvable": True}
            self.threads.append(thread | {"resolved": False, "notes": [note], "project_id": PROJECT_ID})
            return self.threads[-1]
        thread = next(found for found in self.threads if found["id"] == thread_id)
        thread["resolved"] = payload["resolved"]
        return thread

    def _issues(self, method: str, payload: dict[str, object]) -> Any:
        if method == "GET":
            return list(self.issues.values())
        iid = len(self.issues) + 11
        labels = str(payload.get("labels") or "").split(",")
        self.issues[iid] = super()._item("issues", iid) | {"description": payload["description"], "labels": labels}
        return self.issues[iid]

    @staticmethod
    def _edit_issue(issue: dict[str, Any], fields: dict[str, object]) -> dict[str, Any]:
        added = str(fields.get("add_labels") or "").split(",")
        issue.update({name: value for name, value in fields.items() if name != "add_labels"})
        issue["labels"] = [*issue["labels"], *(label for label in added if label)]
        return issue


class FakeSlackLog:
    """The bot backend the log line goes through."""

    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.user_token = "xoxp-owner"
        self.routed_token = "xoxb-bot"
        self.script: list[bool] = []
        self.lines: list[str] = []
        self.attempts = 0

    def resolve_channel_token(self, _channel: str) -> str:
        return self.routed_token

    def post_message(self, *, text: str, **_: object) -> dict[str, object]:
        self.attempts += 1
        delivered = self.script.pop(0) if self.script else self.ok
        if delivered:
            self.lines.append(text)
        return {"ok": delivered, "ts": "1700000000.000100" if delivered else ""}
