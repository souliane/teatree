"""One key for a GitLab project: its decoded, lower-cased path. Every spelling is normalised up to it."""

import re
from collections.abc import Callable
from urllib.parse import quote, unquote

_SEGMENT = r"[a-z0-9_][a-z0-9_.-]*"
_PROJECT_PATH = re.compile(rf"{_SEGMENT}(?:/{_SEGMENT})+")
_PROJECT_ENDPOINT = re.compile(r"/?projects/(?P<ref>[^/?#]+)(?:[/?#]|$)")
_ITEM_URL = re.compile(r"https?://[^/]+/(?P<project>[^?#]+?)/-/")
_LOCAL_ROOTS = frozenset({"home", "tmp", "var", "opt", "mnt", "srv", "root"})
_LOCAL_SEGMENTS = frozenset({"workspace", "t3-workspaces"})


def _local_path_shaped(path: str) -> bool:
    segments = path.split("/")
    return segments[0] in _LOCAL_ROOTS or not _LOCAL_SEGMENTS.isdisjoint(segments)


def declared_project_path(ref: str) -> str:
    path = unquote(ref).strip("/").casefold().removesuffix(".git")
    return path if _PROJECT_PATH.fullmatch(path) else ""


def canonical_project_path(ref: str) -> str:
    path = declared_project_path(ref)
    return "" if _local_path_shaped(path) else path


def read_project_path(ref: str, get_json: Callable[[str], object]) -> str:
    match get_json(f"projects/{quote(ref, safe='')}"):
        case {"path_with_namespace": str(path)}:
            return canonical_project_path(path)
        case _:
            return ""


def project_ref_of(endpoint: str) -> str:
    matched = _PROJECT_ENDPOINT.match(endpoint)
    return matched["ref"] if matched else ""


def mr_commits_endpoint(project_endpoint: str, iid: int) -> str:
    return f"{project_endpoint}/merge_requests/{iid}/commits?per_page=100"


def project_of_item_url(url: str) -> str:
    matched = _ITEM_URL.match(url)
    return canonical_project_path(matched["project"]) if matched else ""


def not_a_project(ref: str) -> str:
    """Plain words for an argument that names no GitLab project: there is nothing anyone could grant access to."""
    return f"{ref} is not a GitLab project path: name the project as namespace/project"
