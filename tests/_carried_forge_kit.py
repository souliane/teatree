"""A ruled checkout on a branch an earlier namespace named, and a GitLab that answers for its merge request 68."""

import contextlib
import json
import os
from collections.abc import Generator
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.api import GitLabAPI
from teatree.core import backend_factory
from teatree.core.models import PullRequest, Ticket, Worktree
from teatree.utils.env import RUN_TASK_ENV
from tests._declared_repos import current_row, declare, entry
from tests._forge_rules_git_kit import Forge, build_forge
from tests._ssh_forge import ssh_forge_env
from tests._stranded_fixtures import route_worker_pushes
from tests.teatree_started_tickets.test_started_tickets import _OVERLAY, _started

CARRIED = "factory/2130-feat-retire-the-old-flow"
SLUG = "example-group/example-product"
REQUEST = f"https://gitlab.com/{SLUG}/-/merge_requests/68"
FORGE_HOST = "gitlab.com"
ADDRESS = f"{FORGE_HOST}/{SLUG}"
OTHER_HOST = "forge.invalid"
OWNER = "the-owner"
PROJECT_ID = 41
_BUILT_FROM_THE_OVERLAY = backend_factory.code_host_for_repo_from_overlay


@dataclass(frozen=True, slots=True)
class ForgeAnswers:
    state: str = "opened"
    source_branch: str = CARRIED
    source_project_id: int = PROJECT_ID
    target_project_id: int = PROJECT_ID
    author: str = OWNER
    default_branch: str = "master"
    listed_default: bool = False
    protected: bool = False
    project_found: bool = True
    user_unreadable: bool = False
    bodies: dict[str, object] = field(default_factory=dict)
    unreadable: bool = False
    request_status: int = httpx.codes.OK
    branch_status: int = httpx.codes.OK

    def respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v4/")
        if (status := self._status(path)) != httpx.codes.OK:
            return httpx.Response(status, json={"message": f"{status} {httpx.codes.get_reason_phrase(status)}"})
        if path in self.bodies:
            return httpx.Response(
                200, content=json.dumps(self.bodies[path]), headers={"Content-Type": "application/json"}
            )
        if (answer := self._answer(path)) is not None:
            return httpx.Response(200, json=answer)
        if not self.project_found:
            return httpx.Response(404, json={"message": "404 Project Not Found"})
        project = path.removeprefix("projects/")
        named = {"path_with_namespace": project, "path": project.rpartition("/")[2]}
        return httpx.Response(200, json={"id": PROJECT_ID, "default_branch": self.default_branch, **named})

    def _status(self, path: str) -> int:
        if self.unreadable or (path == "user" and self.user_unreadable):
            return httpx.codes.FORBIDDEN
        if path.endswith("/merge_requests/68"):
            return self.request_status
        return self.branch_status if "/repository/branches/" in path else httpx.codes.OK

    def _answer(self, path: str) -> object:
        if path == "user":
            return {"username": OWNER}
        if path.endswith("/merge_requests/68"):
            return self._request()
        if "/repository/branches/" in path:
            name = path.partition("/repository/branches/")[2]
            return {"name": name, "protected": self.protected, "default": self.listed_default}
        if path.endswith("/merge_requests"):
            return []
        return None

    def _request(self) -> dict[str, object]:
        return {
            "iid": 68,
            "state": self.state,
            "source_branch": self.source_branch,
            "source_project_id": self.source_project_id,
            "target_project_id": self.target_project_id,
            "author": {"username": self.author},
        }


@dataclass
class ForgeFake:
    """Each read builds a fresh client on *client_host*, so no answer is cached from one case to the next."""

    answers: ForgeAnswers = field(default_factory=ForgeAnswers)
    client_host: str = FORGE_HOST
    asked: list[str] = field(default_factory=list)

    @contextlib.contextmanager
    def served(self) -> Generator["ForgeFake"]:
        real = httpx.HTTPTransport.handle_request

        def handle(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
            if request.url.host in {FORGE_HOST, OTHER_HOST} and request.url.path.startswith("/api/v4/"):
                self.asked.append(request.url.path)
                return self.answers.respond(request)
            return real(transport, request)

        def host(_repo: str) -> GitLabCodeHost:
            return GitLabCodeHost(client=GitLabAPI(token="forge-read", base_url=f"https://{self.client_host}/api/v4"))

        with (
            patch.object(httpx.HTTPTransport, "handle_request", handle),
            patch("teatree.core.backend_factory.code_host_for_repo_from_overlay", side_effect=host),
        ):
            yield self


@contextlib.contextmanager
def overlay_not_installed() -> Generator[None]:
    """The real code-host lookup of a checkout whose pinned overlay is not installed."""
    missing = ImproperlyConfigured("Overlay 'not-installed' not found")
    with (
        patch("teatree.core.backend_factory.code_host_for_repo_from_overlay", _BUILT_FROM_THE_OVERLAY),
        patch("teatree.core.backend_factory.get_overlay", side_effect=missing),
    ):
        yield


def _named_git_transport(forge: Forge) -> Forge:
    """Run Git's SSH service against the fixture while keeping the forge address in porcelain output."""
    forge.global_config.write_text(
        f'[url "ssh://git@{FORGE_HOST}/"]\n\tinsteadOf = https://{FORGE_HOST}/\n', encoding="utf-8"
    )
    return replace(forge, transport_env=ssh_forge_env(forge.root, remote=forge.remote))


def carried_forge(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Forge, Path]:
    """The ruled forge and the guard shim on ``PATH``; the clone is one commit ahead of the pushed *CARRIED*."""
    declare(monkeypatch, [entry("side-project", "example-group/side-project")], branch_prefix="ac/")
    forge = _named_git_transport(build_forge(root))
    route_worker_pushes(forge, root, monkeypatch)
    guard = forge.guard_shim(root / "guard-shim", row=current_row())
    monkeypatch.setenv("PATH", f"{guard.parent}:{os.environ['PATH']}")
    monkeypatch.delenv(RUN_TASK_ENV, raising=False)
    forge.checkout_new(CARRIED)
    forge.commit("src/b.py", "b = 1\n")
    forge.git("push", "-q", "origin", CARRIED)
    forge.commit("src/b.py", "b = 2\n")
    return forge, guard


def carried_row(forge: Forge, branch: str = CARRIED) -> Worktree:
    return Worktree.objects.create(
        ticket=_started(2130, state=Ticket.State.PR_OPENED),
        overlay=_OVERLAY,
        repo_path="example-product",
        branch=branch,
        extra={"worktree_path": str(forge.clone)},
    )


def record_request(
    ticket: Ticket,
    *,
    url: str = REQUEST,
    state: str = PullRequest.State.OPEN,
    holder: Ticket | None = None,
    branch: str = CARRIED,
) -> None:
    """*ticket* records *url* for *branch*; *holder*, by default *ticket*, is the author ticket the request is on."""
    ticket.merge_extra(merge_into_dicts={"pr_url_by_branch": {branch: url}})
    slug = url.partition("://")[2].partition("/")[2].partition("/-/")[0]
    PullRequest.objects.create(ticket=holder or ticket, overlay=_OVERLAY, url=url, repo=slug, iid="68", state=state)
