"""The projects closed to the factory's writes: no new issue, note, label, merge or snippet, bar their exempt issues.

The ``repos`` row marks a repository ``closed`` and lists the issues still open to the factory there. While the row
cannot be read every project counts as closed, so nothing is written on a guess. Project paths are compared in their
canonical form on both sides.
"""

import re
from collections.abc import Callable
from urllib.parse import urldefrag

from teatree.config.repos_row import DeclaredReposError, DeclaredRow
from teatree.utils.forge_repository import canonical_forge_repository
from teatree.utils.url_slug import repo_namespaced_key


class ProjectWriteRefusedError(RuntimeError):
    """The project is closed to the factory's writes: nothing was sent to the forge."""


def declarations_refusal() -> str:
    """Why no forge write goes out: the declared repositories cannot be read or checked; ``""`` once they can."""
    try:
        DeclaredRow.for_writes()
    except DeclaredReposError as exc:
        return f"no forge write goes out: {exc}"
    return ""


def refuses_project(project: str) -> bool:
    return refuses_write(project)


type IssueLookup = Callable[[tuple[int, ...]], int | None]


def refuses_write(project: str, *, issue: int | IssueLookup | None = None) -> bool:
    """Whether a write to *project* is refused; one about an exempt issue, in its own project, is not."""
    try:
        row = DeclaredRow.for_writes()
    except DeclaredReposError:
        return True
    closed = row.closed_projects
    if not (path := canonical_forge_repository(project)):
        return True
    if path not in closed:
        return False
    exempt = closed[path]
    number = issue(exempt) if callable(issue) and exempt else issue
    return number not in exempt


def refuse_write(project: str, *, issue: int | IssueLookup | None = None) -> None:
    if refuses_write(project, issue=issue):
        msg = f"closed to the factory: no writes in {project}"
        raise ProjectWriteRefusedError(msg)


_FORGE_CHANNELS = frozenset({"github", "gitlab"})
_SLUG_ISSUE = re.compile(r"^(?P<project>[^#!\s]+)#(?P<iid>\d+)$")


def _issue_of(target: str, project: str) -> int | None:
    """The issue *target* names when it is an issue of *project*; a merge request or another project's issue is none."""
    if target.startswith(("https://", "http://")):
        target = repo_namespaced_key(urldefrag(target).url)
    named = _SLUG_ISSUE.fullmatch(target)
    if named is None or canonical_forge_repository(named["project"]) != canonical_forge_repository(project):
        return None
    return int(named["iid"])


def project_is_closed(channel: str, destination: str, target: str) -> bool:
    """Whether a send to *destination* about *target* is refused; only an exempt issue, in its project, is not."""
    if channel not in _FORGE_CHANNELS:
        return False
    project = destination.removeprefix(f"{channel}:")
    return refuses_write(project, issue=_issue_of(target, project))
