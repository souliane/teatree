"""Repository-qualified PR indexes with the branch-only cache kept readable."""

from collections.abc import Mapping

from teatree.utils.git_remote import host_from_remote, slug_from_remote
from teatree.utils.pr_ref import project_key
from teatree.utils.url_slug import pr_ref_from_url

_BRANCH_REQUEST_KEYS = ("pr_url_by_branch", "unverified_pr_by_branch")


def repository_branch_key(repository_url: str, branch: str) -> str:
    host = host_from_remote(repository_url)
    reference = pr_ref_from_url(repository_url)
    slug = reference.slug if reference is not None else slug_from_remote(repository_url)
    project = project_key(slug)
    # A colon cannot occur in a Git branch, so qualified and legacy keys cannot collide.
    return f"{host}/{project}::{branch}" if host and slug and branch else ""


def _known_pr_key(url: object, branch: str) -> str:
    return repository_branch_key(url, branch) if isinstance(url, str) and pr_ref_from_url(url) is not None else ""


class UnreadableRequestIndexError(ValueError):
    pass


def _stored_keys(index: Mapping[object, object], expected: str, branch: str) -> list[str]:
    if not expected:
        return []
    keys = [expected] if expected in index else []
    for key in index:
        if not isinstance(key, str) or key == expected:
            continue
        repository, separator, name = key.rpartition("::")
        if separator and name == branch and repository_branch_key(f"https://{repository}", name) == expected:
            keys.append(key)
    return keys


def indexed_pr_url(index: object, branch: str, *, repository_url: str = "", strict: bool = False) -> str:
    if not isinstance(index, Mapping):
        if strict and index is not None:
            msg = "the recorded request index is unreadable"
            raise UnreadableRequestIndexError(msg)
        return ""
    expected = repository_branch_key(repository_url, branch)
    for key in (*_stored_keys(index, expected, branch), branch):
        if key not in index:
            continue
        url = index[key]
        actual = _known_pr_key(url, branch)
        if isinstance(url, str) and url and (actual == expected or not expected):
            return url
        if strict and (key != branch or not actual):
            msg = f"the recorded request for {key} has no matching project address"
            raise UnreadableRequestIndexError(msg)
    return ""


def has_branch_requests(extra: Mapping[str, object]) -> bool:
    return any(extra.get(key) for key in _BRANCH_REQUEST_KEYS)


def branch_requests(
    extra: Mapping[str, object], branch: str, *, repository_url: str, strict: bool = False
) -> tuple[str, str]:
    confirmed, pending = (
        indexed_pr_url(extra.get(key), branch, repository_url=repository_url, strict=strict)
        for key in _BRANCH_REQUEST_KEYS
    )
    return confirmed, pending


def indexed_branch(index: object, url: str) -> str:
    """The branch *index* records *url* for, ``""`` when it records none."""
    if not isinstance(index, Mapping):
        return ""
    return next((str(key).rpartition("::")[2] for key, recorded in index.items() if recorded == url), "")


def records_pr_url(index: object, branch: str, url: str) -> bool:
    if not isinstance(index, Mapping):
        return False
    qualified = _known_pr_key(url, branch)
    return index.get(branch) == url or any(index[key] == url for key in _stored_keys(index, qualified, branch))


def branch_index_update(index: object, url: str, branch: str) -> dict[str, str]:
    updates = {branch: url}
    if not isinstance(index, Mapping):
        return updates
    qualified = _known_pr_key(url, branch)
    previous = index.get(branch)
    previous_key = _known_pr_key(previous, branch)
    if qualified and previous_key and isinstance(previous, str) and qualified != previous_key:
        updates[previous_key] = previous
        updates[qualified] = url
    updates.update(dict.fromkeys(_stored_keys(index, qualified, branch), url))
    return updates
