"""A GitLab project whose audience a test chooses, read through the reader the backends app registers."""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import quote

from teatree.backends.gitlab.client import GitLabCodeHost
from tests.teatree_backends._gitlab_wire import GitLabWire

OWNER = "The-Owner"
PROJECT = "the-owner/factory-smoke"
_READER = "teatree.backends.gitlab.project_audience"


def project_endpoint(project: str = PROJECT) -> str:
    return f"projects/{quote(project, safe='')}"


def members_endpoint(project: str = PROJECT) -> str:
    return f"{project_endpoint(project)}/members/all"


def audience_routes(
    *members: str, project: str = PROJECT, visibility: str = "private", groups: tuple[str, ...] = ()
) -> dict[str, object]:
    return {
        project_endpoint(project): {
            "visibility": visibility,
            "shared_with_groups": [{"group_full_path": group} for group in groups],
        },
        members_endpoint(project): [{"username": member} for member in members],
    }


@contextmanager
def project_seen_by(
    *members: str,
    project: str = PROJECT,
    site: str = "https://gitlab.example",
    failures: dict[str, int] | None = None,
    token_login: str = OWNER,
) -> Iterator[GitLabWire]:
    wire = GitLabWire(
        {"user": {"username": token_login}, **audience_routes(*members, project=project)}, failures=failures
    )
    wire.base_url = f"{site}/api/v4"
    with patch(f"{_READER}.code_host_from_overlay", return_value=GitLabCodeHost(client=wire)):
        yield wire
