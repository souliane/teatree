"""A local GitLab API answering project and issue reads, and the issue tickets a scanner walks over it."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

from teatree.core.models.ticket import Ticket
from teatree.core.overlay import OverlayBase, OverlayConfig
from tests._forge_server import ForgeServer, forge_server

PROJECT = "acme/widgets"
PROJECT_PATH = "/api/v4/projects/acme%2Fwidgets"


class WireOverlay(OverlayBase):
    def __init__(self, api: str) -> None:
        super().__init__()
        self.config = OverlayConfig(gitlab_url=api)

    def get_repos(self) -> list[str]:
        return [PROJECT]

    def get_provision_steps(self, worktree: Any) -> list:
        return []


def issue_url(iid: int) -> str:
    return f"https://gitlab.com/{PROJECT}/-/issues/{iid}"


def tickets(overlay: str, state: str, count: int) -> list[Ticket]:
    return [Ticket.objects.create(overlay=overlay, issue_url=issue_url(n), state=state) for n in range(1, count + 1)]


@contextmanager
def gitlab_api(count: int) -> Generator[tuple[ForgeServer, WireOverlay]]:
    with (
        forge_server() as server,
        patch("teatree.core.authoring_credential.gitlab_token_for_remote", return_value="test-token"),
    ):
        server.payloads[PROJECT_PATH] = {"id": 7, "path_with_namespace": PROJECT, "path": "widgets"}
        for iid in range(1, count + 1):
            server.payloads[f"/api/v4/projects/7/issues/{iid}"] = {"state": "opened", "labels": [], "assignees": []}
        yield server, WireOverlay(f"{server.base}/api/v4")
