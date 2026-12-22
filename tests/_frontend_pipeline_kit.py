"""One frontend merge request on a fake GitLab, with only the HTTP verbs faked."""

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from unittest.mock import patch
from urllib.parse import unquote

import httpx

from teatree.core.models import PullRequest, Session, Task, Ticket, Worktree
from teatree.types import RawAPIDict
from tests._memory_secret_store import store_holding
from tests._merge_chain_fixtures import record_plan

CLIENT = "example-group/example-client"
CLIENT_ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/86"
CLIENT_MR_IID = 9001
CLIENT_MR = f"https://gitlab.com/{CLIENT}/-/merge_requests/{CLIENT_MR_IID}"
HEAD = "c" * 40
OLDER_HEAD = "b" * 40
TOKEN = "fake-read-pat"
PIPELINE_ID = 4100

REQUIRED = (
    {"id": 11, "name": "unit", "status": "success"},
    {"id": 12, "name": "lint", "status": "success"},
    {"id": 13, "name": "build:app", "status": "success"},
    {"id": 14, "name": "build:base", "status": "success"},
)


def pipeline(pipeline_id: int, sha: str, status: str = "success") -> RawAPIDict:
    return {"id": pipeline_id, "sha": sha, "ref": "refs/merge-requests/9001/head", "status": status}


def with_status(job_name: str, status: str) -> list[RawAPIDict]:
    return [{**job, "status": status} if job["name"] == job_name else dict(job) for job in REQUIRED]


@dataclass
class FrontendForge:
    project: str = CLIENT
    head: str = HEAD
    pipelines: list[RawAPIDict] = field(default_factory=lambda: [pipeline(PIPELINE_ID, HEAD)])
    jobs: dict[int, list[RawAPIDict]] = field(default_factory=lambda: {PIPELINE_ID: [dict(job) for job in REQUIRED]})
    broken_route: str = ""
    requests: list[str] = field(default_factory=list)

    def get(self, url: str, **_: object) -> httpx.Response:
        route = unquote(url.partition("?")[0]).removeprefix("https://gitlab.com/api/v4/")
        self.requests.append(route)
        if self.broken_route and route.endswith(self.broken_route):
            return _reply(500, {"message": "500 Internal Server Error"}, url)
        return _reply(200, self._payload(route), url)

    def _payload(self, route: str) -> object:
        mr = f"projects/{self.project}/merge_requests/{CLIENT_MR_IID}"
        if route == mr:
            return {"iid": CLIENT_MR_IID, "sha": self.head, "state": "opened"}
        if route == f"{mr}/pipelines":
            return self.pipelines
        for pipeline_id, rows in self.jobs.items():
            if route == f"projects/{self.project}/pipelines/{pipeline_id}/jobs":
                return rows
        message = f"unexpected GitLab read {route}"
        raise AssertionError(message)


def _reply(status: int, payload: object, url: str) -> httpx.Response:
    return httpx.Response(status, json=payload, request=httpx.Request("GET", url))


@contextmanager
def client_forge(forge: FrontendForge | None = None) -> Iterator[FrontendForge]:
    forge = forge or FrontendForge()
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ))
        os.environ.pop("GITLAB_TOKEN", None)
        stack.enter_context(store_holding({}, default=TOKEN))
        stack.enter_context(patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(forge.get)))
        yield forge


def task_to_test(
    *, issue_url: str = CLIENT_ISSUE, worktree_repos: tuple[str, ...] = (), merge_request: str | None = CLIENT_MR
) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=issue_url, state=Ticket.State.CODED)
    record_plan(ticket)
    for repo in worktree_repos:
        Worktree.objects.create(overlay="t3-teatree", ticket=ticket, repo_path=repo, branch=f"{ticket.pk}-fix")
    if merge_request:
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=merge_request, repo=CLIENT, iid=str(CLIENT_MR_IID)
        )
    session = Session.objects.create(ticket=ticket, agent_id="tester")
    return Task.objects.create(ticket=ticket, session=session, phase="testing")
