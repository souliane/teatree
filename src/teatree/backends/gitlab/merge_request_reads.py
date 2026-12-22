"""The raw GitLab reads a head reader makes: the merge request, its notes and its threads."""

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError
from teatree.core.review.posted_threads import PostedThread, posted_threads
from teatree.types import RawAPIDict


def all_notes(api: GitLabHTTPClient, base: str) -> list[RawAPIDict] | None:
    """Every note of the merge request, or ``None`` when GitLab did not answer with all of them."""
    try:
        return api.get_json_paginated(f"{base}/notes?per_page=100&sort=asc", require_list=True)
    except (TypeError, ValueError):
        return None


def all_threads(api: GitLabHTTPClient, base: str, own_logins: set[str]) -> tuple[PostedThread, ...] | None:
    try:
        raw = api.get_json_paginated(f"{base}/discussions?per_page=100", require_list=True)
    except (TypeError, ValueError):
        return None
    return posted_threads(raw, own_authors=frozenset(own_logins), pr_url="")


def merge_request_object(api: GitLabHTTPClient, endpoint: str) -> RawAPIDict:
    data = api.get_json(endpoint)
    if not isinstance(data, dict):
        msg = f"GitLab answered {endpoint} with no object"
        raise ForgeHeadUnreadableError(msg)
    return data
