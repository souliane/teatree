"""The merge request's own read, ``projects/<repo>/merge_requests/<iid>``: a post and an approval take its state."""

from unittest.mock import DEFAULT
from urllib.parse import urlsplit


def is_merge_request_detail(endpoint: str) -> bool:
    """Whether *endpoint* reads the merge request itself, not one of its sub-resources."""
    segments = urlsplit(endpoint).path.rstrip("/").split("/")
    return len(segments) > 1 and segments[-2] == "merge_requests" and segments[-1].isdigit()


def open_merge_request(**fields: object) -> dict[str, object]:
    """The merge request read open and no draft, with *fields* beside its state."""
    return {"state": "opened", "draft": False, **fields}


def open_merge_request_or_default(endpoint: str) -> object:
    """A mocked ``get_json`` side effect: the merge request reads open, another read answers the mock's return value."""
    return open_merge_request() if is_merge_request_detail(endpoint) else DEFAULT
