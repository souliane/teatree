import re
from collections.abc import Mapping

from teatree.utils.gitlab_project_path import canonical_project_path

_GITHUB_REPOSITORY = re.compile(r"[a-z0-9][a-z0-9-]*/(?!\.{1,2}$)[a-z0-9_.-]+")


def canonical_github_repository(path: str) -> str:
    key = path.casefold()
    return key if _GITHUB_REPOSITORY.fullmatch(key) else ""


def canonical_forge_repository(path: str) -> str:
    return canonical_project_path(path) or canonical_github_repository(path)


def github_repository_name(response: object) -> str:
    name = response.get("full_name") if isinstance(response, Mapping) else None
    return canonical_github_repository(name) if isinstance(name, str) else ""
