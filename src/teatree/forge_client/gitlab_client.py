"""Thin GitLab REST helpers for the live merge-data path.

Kept deliberately small and injectable: every call accepts an optional
``httpx.Client`` so tests inject an ``httpx.MockTransport`` and no live
network or live host is ever touched. Tokens are read from the same
``pass``-store leaves the overlay config itself uses — the pass keys in
the bound ``t3-teatree`` config resolves through overlay/global DB routing before
the declared default — wrapped in a module-level seam the tests can exercise.
This leaf reads secrets directly, never reaching up to the ``DefaultOverlay`` top.

The Slack half of the merge-data path lives in ``slack_client``.

This is a *consumer* of three MR reads, not a code-host backend: core's
``CodeHostBackend`` protocol carries eleven methods and covers only
``get_mr_approvals`` of the three used here, so implementing it would mean
stubbing eight unused methods to share one.
"""

import re
from collections.abc import Mapping
from urllib.parse import quote

import httpx

from teatree.forge_client.pool import api as pooled_http
from teatree.forge_client.pool.pool import retrying_connects
from teatree.seam_default.credentials import read_factory_secret
from teatree.utils.forge import GITLAB_API_URL

GITLAB_API = GITLAB_API_URL

# GitLab's maximum page size, and a walk cap so a server that keeps advertising
# a next page cannot spin the caller forever.
_PER_PAGE = 100
_MAX_PAGES = 50

# https://gitlab.com/<group>/<project>/-/merge_requests/<iid>
_MR_URL_RE = re.compile(
    r"https?://gitlab\.com/(?P<project>[^\s?#]+?)/-/merge_requests/(?P<iid>\d+)",
)


class PageCapExceededError(httpx.HTTPError):
    def __init__(self, path: str) -> None:
        super().__init__(f"{path} still had a next page after {_MAX_PAGES} pages, so the list is incomplete")


def _gitlab_token() -> str:
    """Read the GitLab PAT through the bound overlay's pass-key route."""
    return read_factory_secret("gitlab_token")


def parse_mr_url(url: str) -> tuple[str, str]:
    """Split a GitLab MR URL into ``(project_path, mr_iid)``.

    Raises:
        ValueError: when *url* is not a GitLab merge-request URL.
    """
    match = _MR_URL_RE.search(url)
    if match is None:
        msg = f"{url!r} is not a GitLab merge-request URL"
        raise ValueError(msg)
    return match.group("project"), match.group("iid")


def find_mr_url_in_text(text: str) -> str | None:
    """Return the first GitLab MR URL found in *text*, or ``None``."""
    match = _MR_URL_RE.search(text)
    return match.group(0) if match else None


def _headers(token: str | None) -> dict[str, str]:
    return {"PRIVATE-TOKEN": _gitlab_token() if token is None else token}


def gitlab_request(
    method: str,
    path: str,
    *,
    client: httpx.Client | None,
    token: str | None = None,
    body: Mapping[str, object] | None = None,
) -> httpx.Response:
    url = f"{GITLAB_API}{path}"
    if client is not None:
        return client.request(method, url, follow_redirects=False, headers=_headers(token), json=body)
    return retrying_connects(lambda: pooled_http.request(method, url, headers=_headers(token), json=body))


def gitlab_get(path: str, *, client: httpx.Client | None, token: str | None = None) -> dict | list:
    response = gitlab_request("GET", path, client=client, token=token)
    response.raise_for_status()
    result: dict | list = response.json()
    return result


def gitlab_get_list(path: str, *, client: httpx.Client | None, token: str | None = None) -> list[dict]:
    """Every page of an offset-paginated list endpoint, following ``X-Next-Page``.

    A sibling of :func:`gitlab_get` rather than a change to it: the two
    single-object readers must keep returning the body verbatim. GitLab's
    default page size is 20, so a one-request read of a list endpoint truncates
    silently — and the discussions list feeds a merge decision.
    """
    separator = "&" if "?" in path else "?"
    items: list[dict] = []
    page = 1
    for _ in range(_MAX_PAGES):
        response = gitlab_request(
            "GET", f"{path}{separator}per_page={_PER_PAGE}&page={page}", client=client, token=token
        )
        response.raise_for_status()
        items.extend(response.json())
        next_page = response.headers.get("X-Next-Page", "").strip()
        if not next_page.isdigit():
            break
        page = int(next_page)
    else:
        raise PageCapExceededError(path)
    return items


def get_merge_request(project: str, iid: str, *, client: httpx.Client | None = None) -> dict:
    """Fetch a single merge request (title, description, target_branch, …)."""
    result = gitlab_get(f"/projects/{quote(project, safe='')}/merge_requests/{iid}", client=client)
    return dict(result)


def get_mr_discussions(project: str, iid: str, *, client: httpx.Client | None = None) -> list[dict]:
    """Fetch all discussion threads for a merge request."""
    return gitlab_get_list(
        f"/projects/{quote(project, safe='')}/merge_requests/{iid}/discussions",
        client=client,
    )


def get_mr_approvals(project: str, iid: str, *, client: httpx.Client | None = None) -> dict:
    """Fetch the approval state for a merge request."""
    result = gitlab_get(
        f"/projects/{quote(project, safe='')}/merge_requests/{iid}/approvals",
        client=client,
    )
    return dict(result)
