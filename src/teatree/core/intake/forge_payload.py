"""The one reader of forge item fields GitHub and GitLab spell differently; labels: ``label_admission``."""

import datetime as dt
from collections.abc import Mapping
from typing import cast

from teatree.types import RawAPIDict

#: An item's page in the forge's web UI: GitLab REST says ``web_url``, GitHub ``html_url``; GitHub's ``url`` is its API.
WEB_PAGE_KEYS = ("web_url", "html_url")
#: GitLab webhooks name the page ``url`` too, so a reader of GitLab payloads also takes it.
WEB_URL_KEYS = (*WEB_PAGE_KEYS, "url")
LOGIN_KEYS = ("username", "login")
BODY_KEYS = ("description", "body")
AUTHOR_KEYS = ("author", "user")
#: A merge request's source branch: ``source_branch`` on GitLab and in GitHub's detail, ``headRefName`` in GraphQL.
SOURCE_BRANCH_KEYS = ("source_branch", "headRefName")


def _first_str(item: RawAPIDict, keys: tuple[str, ...]) -> str:
    return next((value for key in keys if isinstance(value := item.get(key), str) and value), "")


def web_url_of(item: RawAPIDict) -> str:
    return _first_str(item, WEB_URL_KEYS)


def web_page_of(item: RawAPIDict) -> str:
    """The item's page; ``""`` when the payload names none, never its API address."""
    return _first_str(item, WEB_PAGE_KEYS)


def login_of(user: object) -> str:
    return _first_str(cast("RawAPIDict", user), LOGIN_KEYS).strip() if isinstance(user, dict) else ""


def author_of(item: RawAPIDict) -> str:
    """The handle that filed *item*; ``""`` reads as untrusted, never as a wildcard."""
    return next((login for key in AUTHOR_KEYS if (login := login_of(item.get(key)))), "")


def body_of(item: RawAPIDict) -> str:
    return _first_str(item, BODY_KEYS)


def source_branch_of(item: RawAPIDict) -> str:
    head = item.get("head")
    return _first_str(item, SOURCE_BRANCH_KEYS) or (_first_str(head, ("ref",)) if isinstance(head, dict) else "")


def created_at_of(item: RawAPIDict) -> dt.datetime | None:
    """When *item* was filed, the intake queue's ordering key; a naive stamp is UTC, as both forges emit."""
    raw = item.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        moment = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.UTC)


def head_sha(pr: RawAPIDict) -> str:
    """The PR's head commit SHA across forge shapes, or ``""`` when absent.

    GitLab MR list endpoints expose a top-level ``sha``; GitHub PRs nest it
    under ``head.sha``; GitLab MR detail endpoints carry it under
    ``diff_refs.head_sha``.
    """
    sha = pr.get("sha")
    if isinstance(sha, str):
        return sha
    head = pr.get("head")
    if isinstance(head, dict):
        nested = cast("RawAPIDict", head).get("sha")
        if isinstance(nested, str):
            return nested
    diff_refs = pr.get("diff_refs")
    if isinstance(diff_refs, dict):
        nested = cast("RawAPIDict", diff_refs).get("head_sha")
        if isinstance(nested, str):
            return nested
    return ""


def gitlab_closed_or_draft(detail: Mapping[str, object]) -> bool:
    state = detail.get("state")
    return detail.get("draft") is True or (isinstance(state, str) and state in {"merged", "closed"})
