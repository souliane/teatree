"""Who may push to a GitLab project."""

from typing import Final
from urllib.parse import quote_plus

from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo

#: GitLab's lowest access level that pushes to a project.
_DEVELOPER_ACCESS: Final = 30


def may_write(client: GitLabAPI, project: ProjectInfo | None, login: str) -> bool:
    """Whether *login* is a member of *project* who may push to it; a failed read raises."""
    if project is None or not login:
        return False
    members = client.get_json_paginated(
        f"projects/{project.project_id}/members/all?query={quote_plus(login)}&per_page=100", require_list=True
    )
    levels = [
        member.get("access_level")
        for member in members
        if str(member.get("username") or "").casefold() == login.casefold()
    ]
    return any(isinstance(level, int) and level >= _DEVELOPER_ACCESS for level in levels)
