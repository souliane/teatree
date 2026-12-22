"""GitLab's read interface.

A read takes any client with the GET surface below, so this module imports nothing
that can write. The remaining GitLab reads live in :mod:`teatree.backends.gitlab.pr_reads`.
"""

from typing import Protocol

from teatree.types import RawAPIDict
from teatree.utils.gitlab_project_path import mr_commits_endpoint

__all__ = ["list_pr_commits"]


class _ReadClient(Protocol):
    def get_json_paginated(self, endpoint: str) -> list[RawAPIDict]: ...  # pragma: no branch


class _Project(Protocol):
    @property
    def project_id(self) -> int: ...  # pragma: no branch


def list_pr_commits(client: _ReadClient, project: _Project | None, *, pr_iid: int) -> list[RawAPIDict]:
    if project is None:
        return []
    return client.get_json_paginated(mr_commits_endpoint(f"projects/{project.project_id}", pr_iid))
