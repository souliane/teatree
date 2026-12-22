"""One factory merge request on a fake GitLab, with only the HTTP verbs faked.

Every call is recorded with the token that made it, so a test can say who approved, who noted and who merged.
"""

import os
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from unittest.mock import patch

import httpx

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.types import RawAPIDict
from tests._fake_gitlab_merge_request import HEAD
from tests._memory_secret_store import store_holding

FACTORY_SLUG = "example-group/tooling/example-factory"
FACTORY_IID = 593
FACTORY_MR_URL = f"https://gitlab.com/{FACTORY_SLUG}/-/merge_requests/{FACTORY_IID}"
OPERATOR_TOKEN = "fake-operator-pat"
DEFAULT_TOKEN = "fake-default-pat"
OPERATOR = "the-owner"
BOT = "factory-bot"
_MR_PATH = re.compile(r"/merge_requests/(?P<iid>\d+)(?P<action>/[a-z_]+)?(?:\?|$)")


@dataclass
class FakeForge:
    users: dict[str, str]
    author: str = BOT
    notes: list[RawAPIDict] = field(default_factory=list)
    approvers: list[str] = field(default_factory=list)
    merged_by: str = ""
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def get(self, url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        return self._answer("GET", url, headers, {})

    def post(
        self, url: str, *, headers: dict[str, str], json: dict[str, object] | None = None, **_: object
    ) -> httpx.Response:
        return self._answer("POST", url, headers, json or {})

    def put(
        self, url: str, *, headers: dict[str, str], json: dict[str, object] | None = None, **_: object
    ) -> httpx.Response:
        return self._answer("PUT", url, headers, json or {})

    def tokens_that(self, method: str, action: str) -> list[str]:
        return [token for verb, path, token in self.calls if verb == method and path.endswith(action)]

    def _answer(self, method: str, url: str, headers: dict[str, str], body: dict[str, object]) -> httpx.Response:
        token = headers.get("PRIVATE-TOKEN") or headers.get("Authorization", "").removeprefix("Bearer ")
        path = url.partition("?")[0]
        self.calls.append((method, path, token))
        user = self.users.get(token)
        if user is None:
            return _reply(401, {"message": "401 Unauthorized"}, method, url)
        if path.endswith("/user"):
            return _reply(200, {"username": user}, method, url)
        if re.search(r"/projects/[^/]+$", path):
            return _reply(200, {"merge_method": "merge", "merge_trains_enabled": False}, method, url)
        matched = _MR_PATH.search(url)
        assert matched, f"unexpected GitLab call {method} {url}"
        status, payload = self._merge_request_call(method, matched["action"] or "", user, body)
        return _reply(status, payload, method, url)

    def _merge_request_call(
        self, method: str, action: str, user: str, body: dict[str, object]
    ) -> tuple[int, RawAPIDict | list[RawAPIDict]]:
        status, payload = 200, {}
        match (method, action):
            case ("GET", ""):
                payload = self._detail()
            case ("GET", "/discussions"):
                payload = [{"notes": [note]} for note in self.notes]
            case ("GET", "/draft_notes"):
                payload = []
            case ("GET", "/approvals"):
                payload = {"approved_by": [{"user": {"username": name}} for name in self.approvers]}
            case ("POST", "/notes"):
                self.notes.append({"id": 900 + len(self.notes), "body": body["body"], "author": {"username": user}})
                status, payload = 201, self.notes[-1]
            case ("POST", "/approve"):
                refused = user == self.author or user in self.approvers
                status = 401 if refused else 201
                self.approvers += [] if refused else [user]
            case ("PUT", "/merge"):
                self.merged_by = user
                payload = {"state": "merged", "merge_commit_sha": "abcdef1234567890abcdef1234567890abcdef12"}
            case _:
                unexpected = f"unexpected GitLab call {method} {action}"
                raise AssertionError(unexpected)
        return status, payload

    def _detail(self) -> RawAPIDict:
        detail: RawAPIDict = {
            "state": "merged" if self.merged_by else "opened",
            "draft": False,
            "sha": HEAD,
            "author": {"username": self.author},
            "title": "feat: a change",
        }
        if self.merged_by:
            detail["merge_user"] = {"username": self.merged_by}
        return detail


def bot_merge_request() -> GitLabMergeRequest:
    client = GitLabHTTPClient(token=DEFAULT_TOKEN, base_url="https://gitlab.com/api/v4")
    return GitLabMergeRequest(url=FACTORY_MR_URL, project=FACTORY_SLUG, iid=FACTORY_IID, client=client)


def _reply(status: int, payload: object, method: str, url: str) -> httpx.Response:
    return httpx.Response(status, json=payload, request=httpx.Request(method, url))


@contextmanager
def factory_forge(*, author: str = BOT, notes: list[RawAPIDict] | None = None) -> Iterator[FakeForge]:
    forge = FakeForge(users={OPERATOR_TOKEN: OPERATOR, DEFAULT_TOKEN: BOT}, author=author, notes=notes or [])
    entries = {"gitlab/pat": DEFAULT_TOKEN}
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ))
        os.environ.pop("GITLAB_TOKEN", None)
        stack.enter_context(store_holding(entries))
        for verb in ("get", "post", "put"):
            stack.enter_context(
                patch(f"teatree.utils.forge_http.ForgeSession.{verb}", staticmethod(getattr(forge, verb)))
            )
        yield forge
