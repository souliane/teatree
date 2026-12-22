"""A forge verb's repository argument as a GitLab project: a local directory names the project of its remote."""

import re
from pathlib import Path
from urllib.parse import quote, unquote

from teatree.utils.git_remote import host_from_remote, slug_from_remote
from teatree.utils.git_run import run as git_read
from teatree.utils.gitlab_project_path import canonical_project_path

EXAMPLE_PROJECT = "group/project"
_DOT_SEGMENTS = frozenset({".", ".."})
_DECODINGS = 3
DOT_SEGMENT_REFUSAL = "the endpoint has a dot or empty path segment, which the server resolves to another route"


class NotAProjectError(ValueError):
    """The argument is a local directory with no GitLab remote: no access request may follow from it."""


def local_directory(argument: str) -> Path | None:
    """The existing directory *argument* names: absolute, ``.``/``~`` relative, a bare name, or slash-stripped."""
    text = argument.strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not text.startswith(("/", ".", "~")) and "/" in text:
        path = Path("/" + text)  # an absolute path whose leading slash was lost; a namespace/project never counts
    return path if path.is_dir() else None


def remote_project(directory: Path, *, host: str = "", remote: str = "", push: bool = False) -> str:
    """The project of *directory*'s first GitLab remote, origin first, on *host* when one is named; ``""`` if none."""
    names = [remote] if remote else sorted(git_read(repo=str(directory), args=["remote"]).split(), key="origin".__ne__)
    for name in names:
        url = git_read(repo=str(directory), args=["remote", "get-url", *(["--push"] if push else []), name])
        found = host_from_remote(url)
        if found == host if host else "gitlab" in found:
            return slug_from_remote(url)
    return ""


def no_gitlab_remote(directory: Path | str) -> str:
    return f"{directory} is a local directory with no GitLab remote: name the project, for example {EXAMPLE_PROJECT}"


def project_of_repo_argument(argument: str, *, host: str = "") -> str:
    """The GitLab project *argument* names: a project, a remote URL, or a local directory's remote."""
    if host_from_remote(argument):
        return slug_from_remote(argument)
    directory = local_directory(argument)
    if directory is None:
        return argument
    project = remote_project(directory, host=host)
    if not project:
        raise NotAProjectError(no_gitlab_remote(directory))
    return project


def project_endpoint(argument: str) -> str:
    """The REST path of the project *argument* names, its identifier URL-encoded."""
    project = project_of_repo_argument(argument)
    return f"projects/{quote(canonical_project_path(project) or project, safe='')}"


def has_dot_segment(endpoint: str) -> bool:
    """Whether *endpoint* holds a dot or empty path segment, which the server resolves to another route."""
    text = re.split(r"[?#]", endpoint, maxsplit=1)[0].lstrip("/")
    if "" in text.split("/"):
        return True
    for _ in range(_DECODINGS):
        text = unquote(text)
        if _DOT_SEGMENTS & set(text.split("/")):
            return True
    return False


def train_car_endpoint(project: str, iid: int) -> str:
    """The request's own car on its merge train: a GET reads that one car, a POST joins the train."""
    return f"{project}/merge_trains/merge_requests/{iid}"
