"""Shared test-infra helper: a scripted GitLab REST client for the §17.4 keystone merge tests.

Only the forge HTTP call is faked; ``GitLabCodeHost``, the merge RPC and every teatree model run
for real. Bind a client to every ``GitLabCodeHost`` built inside a block with :func:`patch_gitlab`.
"""

import json
import re
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

import httpx

from teatree.core.review.self_review_note import MARKER_PREFIX

SHA = "a" * 40
PR_IID = 120
MERGE_LOGIN = "merge-bot"
PROJECT_ID = 42
GITLAB_SLUG = "acme/widget"
GITLAB_ISSUE_URL = "https://gitlab.com/acme/widget/-/issues/120"
MR_TITLE = "Tidy the widget"
MR_DESCRIPTION = "Tidies the widget."
_CLOSED_BY = re.compile(r"/issues/(\d+)/closed_by\?")


def gitlab_response(status: int, body: str) -> httpx.Response:
    return httpx.Response(status, text=body, request=httpx.Request("PUT", "https://gitlab.example/api"))


@dataclass(kw_only=True, eq=False)
class GitLabApiStub:
    """Scripted GitLab REST payloads keyed by endpoint; records every endpoint hit."""

    sha: str = SHA
    draft: bool = False
    state: str = "opened"
    pipeline_status: str = "success"
    merge_status: int = 200
    train_join_status: int = httpx.codes.CREATED
    merge_body: str = ""
    merge_sha: str = "merged0deadbeef"
    merge_commit_sha: str | None = None
    merge_responses: Iterable[httpx.Response] | None = None
    merge_request_override: object | None = None
    title: str = MR_TITLE
    description: str = MR_DESCRIPTION
    author: str = MERGE_LOGIN
    #: Who published the code review note, one of our own logins.
    note_author: str = MERGE_LOGIN
    same_repo: bool | None = None
    web_url: str = ""
    changed_paths: tuple[str, ...] = ("README.md",)
    squash: bool = False
    project: dict[str, object] = field(default_factory=dict)
    closed_by: Mapping[int, int] = field(default_factory=dict)
    closing_repo: str = GITLAB_SLUG
    calls: list[str] = field(default_factory=list, init=False)
    merge_payloads: list[dict[str, object]] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        if self.merge_responses is not None:
            self.merge_responses = iter(self.merge_responses)

    @property
    def merged(self) -> bool:
        return self.state == "merged"

    def _merge_request(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "iid": PR_IID,
            "sha": self.sha,
            "draft": self.draft,
            "state": self.state,
            "squash": self.squash,
            "title": self.title,
            "description": self.description,
        }
        if self.merged:
            payload["merge_commit_sha"] = self.merge_sha if self.merge_commit_sha is None else self.merge_commit_sha
        if self.author:
            payload["author"] = {"username": self.author}
        if self.same_repo is not None:
            payload["source_project_id"] = PROJECT_ID
            payload["target_project_id"] = PROJECT_ID if self.same_repo else PROJECT_ID + 1
        if self.web_url:
            payload["web_url"] = self.web_url
        return payload

    def get_json(self, endpoint: str) -> object:
        self.calls.append(endpoint)
        if "/pipelines" in endpoint:
            return [{"id": 12345, "status": self.pipeline_status, "sha": self.sha}]
        if "/merge_requests/" in endpoint:
            if isinstance(self.merge_request_override, Exception):
                raise self.merge_request_override
            return self._merge_request() if self.merge_request_override is None else self.merge_request_override
        if endpoint.startswith("projects/") and "/" not in endpoint.removeprefix("projects/"):
            return self.project
        return {}

    def current_username(self) -> str:
        return MERGE_LOGIN

    def _published_review_note(self) -> dict[str, object]:
        """The code review note our own merge request carries at its head, which its merge waits for."""
        body = f"{MARKER_PREFIX} sha={self.sha.lower()} verdict=merge_safe -->"
        return {"id": 901, "author": {"username": self.note_author}, "body": body}

    def resolve_project(self, repo: str) -> object:
        """The project the draft probe resolves before it can read the MR.

        Without it the probe names no project, answers UNKNOWN, and the keystone refuses
        to merge — correct for an unread probe, and it would fail every merge test here
        for a reason none of them is about.
        """
        self.calls.append(f"resolve_project:{repo}")
        return SimpleNamespace(project_id=PROJECT_ID, full_path=repo, default_branch="main")

    def resolve_project_from_remote(self, repo: str) -> object:
        return self.resolve_project(repo)

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        del require_list
        if (found := _CLOSED_BY.search(endpoint)) and (closing := self.closed_by.get(int(found[1]))):
            url = f"https://gitlab.com/{self.closing_repo}/-/merge_requests/{closing}"
            return [{"state": "merged", "target_branch": "main", "web_url": url}]
        self.calls.append(endpoint)
        if endpoint.partition("?")[0].endswith("/notes"):
            return [self._published_review_note()]
        # A real open MR always changes >=1 file, so an empty diff is a failed read
        # the substrate gate holds on.
        return [{"new_path": path} for path in self.changed_paths] if "/diffs" in endpoint else []

    def put_response(
        self,
        endpoint: str,
        payload: dict[str, object] | None = None,
        *,
        idempotent: bool = True,
    ) -> httpx.Response:
        self.calls.append(endpoint)
        if not endpoint.endswith("/merge"):
            self.squash = bool((payload or {}).get("squash", self.squash))
            return gitlab_response(httpx.codes.OK, json.dumps(self._merge_request()))
        self.merge_payloads.append(dict(payload or {}))
        response = self._merge_response()
        if response.is_success:
            self.state = "merged"
        return response

    def post_response(self, endpoint: str, payload: dict[str, object] | None = None) -> httpx.Response:
        self.calls.append(endpoint)
        self.merge_payloads.append(dict(payload or {}))
        # GitLab answers the first page of the train's cars: twenty rows that need not hold the car it just made.
        iid = int(endpoint.rpartition("/")[2])
        cars = [{"id": 100 + n, "merge_request": {"iid": iid + 1 + n}, "status": "merged"} for n in range(20)]
        scheduled = self.train_join_status == httpx.codes.ACCEPTED
        return gitlab_response(self.train_join_status, json.dumps([] if scheduled else cars))

    def _merge_response(self) -> httpx.Response:
        if self.merge_responses is not None:
            return next(self.merge_responses)
        if self.merge_status != httpx.codes.OK:
            return gitlab_response(self.merge_status, self.merge_body)
        body = self.merge_body or json.dumps({"id": PR_IID, "state": "merged", "merge_commit_sha": self.merge_sha})
        return gitlab_response(httpx.codes.OK, body)


class FailingGitLabClient(GitLabApiStub):
    """Every read raises — the forge is unreachable / unauthorised."""

    def get_json(self, endpoint: str) -> object:
        self.calls.append(endpoint)
        message = "401 Unauthorized"
        raise httpx.HTTPStatusError(
            message,
            request=httpx.Request("GET", f"https://gitlab.example/{endpoint}"),
            response=httpx.Response(httpx.codes.UNAUTHORIZED),
        )


class PipelinesGitLabClient(GitLabApiStub):
    """Serves a hand-written pipeline list; every other read is the default MR."""

    def __init__(self, pipelines: list[dict[str, object]]) -> None:
        super().__init__()
        self._pipelines = pipelines

    def get_json(self, endpoint: str) -> object:
        if "/pipelines" in endpoint:
            self.calls.append(endpoint)
            return self._pipelines
        return super().get_json(endpoint)


class UnreadablePipelinesGitLabClient(GitLabApiStub):
    """The pipelines endpoint is down; every other read is the default MR."""

    def get_json(self, endpoint: str) -> object:
        if "/pipelines" in endpoint:
            self.calls.append(endpoint)
            message = "pipelines endpoint is down"
            raise httpx.ConnectError(message)
        return super().get_json(endpoint)


class ScriptedMergeGitLabClient(GitLabApiStub):
    """Answers each merge PUT from a scripted queue — the retry-sequence stub."""

    def __init__(self, responses: list[httpx.Response]) -> None:
        super().__init__(merge_responses=responses)


class RepoKeyedGitLabClient(GitLabApiStub):
    """Answers each repository's merge request with the head registered for it, any other with ``other_sha``."""

    def __init__(self, heads_by_repo: Mapping[str, str], *, other_sha: str) -> None:
        super().__init__(sha=other_sha)
        self._heads_by_repo = dict(heads_by_repo)
        self._heads_by_project = {quote(repo, safe=""): sha for repo, sha in heads_by_repo.items()}
        self._other_sha = other_sha

    def resolve_project(self, repo: str) -> object:
        self.sha = self._heads_by_repo.get(repo, self._other_sha)
        return super().resolve_project(repo)

    def get_json(self, endpoint: str) -> object:
        self.sha = next(
            (sha for project, sha in self._heads_by_project.items() if f"projects/{project}/" in endpoint),
            self._other_sha,
        )
        return super().get_json(endpoint)

    def merge_endpoints(self) -> list[str]:
        return [call for call in self.calls if call.endswith("/merge")]


def patch_gitlab(client: object) -> AbstractContextManager[object]:
    """Bind every ``GitLabCodeHost`` built inside the block to *client*."""
    return patch("teatree.backends.gitlab.client.get_client", return_value=client)
