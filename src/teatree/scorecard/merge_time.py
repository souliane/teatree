"""When the forge says a merge request merged, for a ticket whose merge request is not carded yet."""

from datetime import datetime

import httpx

from teatree.forge_client.github_pull_request import request_at
from teatree.forge_client.gitlab_merge_request import MergeRequestUnreadableError


class MergeTimeUnreadableError(LookupError):
    pass


def forge_merged_at(url: str) -> datetime:
    try:
        return datetime.fromisoformat(str(request_at(url).detail()["merged_at"]))
    except (httpx.HTTPError, MergeRequestUnreadableError, KeyError, TypeError, ValueError) as unreadable:
        msg = f"the merge time of {url} cannot be read yet ({type(unreadable).__name__}); record the wait later"
        raise MergeTimeUnreadableError(msg) from unreadable
