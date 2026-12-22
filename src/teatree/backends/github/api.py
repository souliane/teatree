"""GitHub's REST and GraphQL transport over the pooled forge client: the reads, and the one guarded write entry.

A failed request raises :class:`CommandFailedError` whose text carries ``HTTP <status>``, which its ``http_status``
reads; no ``gh`` binary is involved.
"""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import cast
from urllib.parse import quote, urlparse

import httpx

from teatree.backends.forge_pool import client_for_url
from teatree.backends.github.call_failure import call_failure
from teatree.backends.github.issue_refs import comment_issue_number
from teatree.backends.github.read_targets import search_project, vet_read
from teatree.config.closed_projects import ProjectWriteRefusedError, refuse_write
from teatree.config.repos_row import RepoAction, allows
from teatree.core.overlays.forge_write_hook import forge_write_hook
from teatree.types import ForgeListing, RawAPIDict
from teatree.utils.forge import GITHUB_API_URL, auth_headers
from teatree.utils.forge_repository import canonical_github_repository, github_repository_name
from teatree.utils.forge_write_request import WriteRequest, classify, classify_mutation
from teatree.utils.forge_write_routes import with_project_ref
from teatree.utils.graphql_document import GraphqlRefusalError, operation_types
from teatree.utils.run import CommandFailedError
from teatree.utils.throttled_log import warn_throttled
from teatree.utils.write_landing import write_landed

logger = logging.getLogger(__name__)

FORGE_TIMEOUT_SECONDS = 60.0
WRITES_REFUSED = "a GitHub write goes only through the one write entry, which the forge-write guard vets"
_MAX_PAGES = 1000
#: The App's own calls, each with its method and whether it takes the App's JWT.
_APP_ENDPOINTS = (
    ("POST", re.compile(r"app/installations/[0-9]+/access_tokens"), True),
    ("POST", re.compile(r"app-manifests/[A-Za-z0-9_-]{1,128}/conversions"), False),
    ("GET", re.compile(r"app"), True),
)


def _refused() -> Exception:
    """A withheld write, which every forge-write caller already degrades on."""
    from teatree.core.send_proxy import OutboundBlockedError

    return OutboundBlockedError(WRITES_REFUSED)


def api_url(endpoint: str) -> str:
    return f"{GITHUB_API_URL}/{endpoint.lstrip('/')}"


def _headers(endpoint: str, token: str, *, raw: bool = False) -> dict[str, str]:
    if not token:
        raise CommandFailedError(["GET", endpoint], 4, "", "no GitHub token resolved; refusing an anonymous request")
    return {**auth_headers("github", token), **({"Accept": "application/vnd.github.raw+json"} if raw else {})}


def _request(
    method: str, url: str, *, token: str, payload: Mapping[str, object] | None = None, raw: bool = False
) -> httpx.Response:
    try:
        return client_for_url(url).request(
            method, url, headers=_headers(url, token, raw=raw), payload=payload, timeout=FORGE_TIMEOUT_SECONDS
        )
    except httpx.RequestError as exc:
        raise CommandFailedError([method, url], 1, "", f"GitHub API: {type(exc).__name__}: {exc}") from exc


def _send(method: str, url: str, *, token: str, payload: RawAPIDict | None = None, raw: bool = False) -> httpx.Response:
    if method == "GET":
        vet_read(url)
    response = _request(method, url, token=token, payload=payload, raw=raw)
    if response.is_error:
        raise call_failure([method, url], response)
    return response


def _json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError as exc:
        raise CommandFailedError([response.request.method, str(response.url)], 1, "", "GitHub API: no JSON") from exc


def api_get(endpoint: str, *, token: str) -> object:
    return _json(_send("GET", api_url(endpoint), token=token))


class RepositoryFile:
    @staticmethod
    def read(repo: str, path: str, *, sha: str, token: str) -> bytes:
        """The bytes of the file at *sha* instead of its JSON record, which leaves a file over 1 MB out."""
        return _send("GET", api_url(f"repos/{repo}/contents/{quote(path)}?ref={sha}"), token=token, raw=True).content


def api_succeeds(endpoint: str, *, token: str) -> bool:
    """Whether a GET answers 2xx; GitHub answers some yes/no questions with 204 and no body."""
    try:
        _send("GET", api_url(endpoint), token=token)
    except CommandFailedError:
        return False
    return True


def _pages(endpoint: str, *, token: str) -> list[object]:
    url = api_url(endpoint)
    origin = urlparse(url).netloc
    pages: list[object] = []
    for _ in range(_MAX_PAGES):
        response = _send("GET", url, token=token)
        pages.append(_json(response))
        next_url = response.links.get("next", {}).get("url")
        if not next_url:
            return pages
        if urlparse(next_url).netloc != origin:
            raise CommandFailedError(["GET", endpoint], 1, "", "GitHub API: pagination crossed forge host")
        url = next_url
    raise CommandFailedError(["GET", endpoint], 1, "", "GitHub API: pagination limit exceeded")


def api_get_paginated(endpoint: str, *, token: str, strict: bool = False, items_key: str = "") -> list[RawAPIDict]:
    """Collect list pages, or a counted object collection whose declared total must be complete."""
    items: list[RawAPIDict] = []
    total: int | None = None
    for page in _pages(endpoint, token=token):
        entries = page
        if items_key:
            if (
                not isinstance(page, dict)
                or type(count := page.get("total_count")) is not int
                or count < 0
                or (total is not None and count != total)
            ):
                msg = f"GitHub {endpoint} returned an invalid or changing total_count"
                raise ValueError(msg)
            total = count
            entries = page.get(items_key)
        if (strict or items_key) and (
            not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries)
        ):
            msg = f"GitHub {endpoint} returned a non-list page or a non-object item"
            raise ValueError(msg)
        if isinstance(entries, list):
            items.extend(item for item in entries if isinstance(item, dict))
    if total is not None and len(items) != total:
        msg = f"GitHub {endpoint} returned {len(items)} of {total} items"
        raise ValueError(msg)
    return items


def api_search(endpoint: str, *, token: str) -> list[RawAPIDict]:
    return SearchListing.read(endpoint, token=token).rows


class SearchListing:
    @staticmethod
    def read(endpoint: str, *, token: str) -> ForgeListing:
        """Every page of a search; GitHub serves at most 1000 hits, and a server timeout's partial sample refuses."""
        items: list[RawAPIDict] = []
        matched = 0
        for page in _pages(endpoint, token=token):
            if (
                not isinstance(page, dict)
                or type(count := page.get("total_count")) is not int
                or count < 0
                or not isinstance(found := page.get("items"), list)
                or not all(isinstance(item, dict) for item in found)
            ):
                msg = f"GitHub search {endpoint} returned an invalid result page"
                raise ValueError(msg)
            if page.get("incomplete_results", False) is not False:
                msg = f"GitHub search {endpoint} returned incomplete results (the server timed out)"
                raise ValueError(msg)
            matched = max(matched, count)
            items.extend(found)
        truncated = matched > len(items)
        if truncated:
            warn_throttled(
                logger,
                f"github-search-capped:{endpoint}",
                "GitHub search %s matched %d results but returns %d; the rest are missing from this list",
                endpoint,
                matched,
                len(items),
            )
        row = vet_read(api_url(endpoint))
        if row.restricts_reads("github"):
            items = [item for item in items if allows(search_project(item), RepoAction.READ, forge="github", row=row)]
        return ForgeListing(items, truncated=truncated)


def api_graphql(query: str, variables: RawAPIDict, *, token: str) -> RawAPIDict:
    """A GraphQL query; a mutation is a write and goes through :func:`api_write`."""
    try:
        reads_only = set(operation_types(query)) <= {"query", "fragment"}
    except GraphqlRefusalError as exc:
        raise _refused() from exc
    if not reads_only:
        raise _refused()
    url = api_url("graphql")
    owner, name = variables.get("owner"), variables.get("name")
    project = f"{owner}/{name}" if isinstance(owner, str) and isinstance(name, str) else ""
    vet_read(url, project=project)
    payload = _json(_send("POST", url, token=token, payload={"query": query, "variables": variables}))
    if not isinstance(payload, dict):
        raise CommandFailedError(["POST", "graphql"], 1, "", "GitHub GraphQL: no JSON object")
    return cast("RawAPIDict", payload)


@dataclass(frozen=True, slots=True)
class _GuardedClient:
    """What the forge-write guard asks of a client: the API it talks to, an item read, and a cache to clear."""

    token: str = field(repr=False)
    base_url: str = GITHUB_API_URL

    def get_json(self, endpoint: str) -> object:
        try:
            return api_get(endpoint, token=self.token)
        except CommandFailedError as exc:
            raise httpx.HTTPError(exc.stderr) from exc

    @staticmethod
    def clear_response_cache() -> None:
        return None


class ReviewThread:
    @staticmethod
    def repository(thread: str, *, token: str) -> str:
        """The repository a pull request review thread belongs to, ``""`` when GitHub does not say."""
        if not thread:
            return ""
        read = api_graphql(
            "query($id: ID!) { node(id: $id) { ... on PullRequestReviewThread { "
            "pullRequest { repository { nameWithOwner } } } } }",
            {"id": thread},
            token=token,
        )
        match read:
            case {"data": {"node": {"pullRequest": {"repository": {"nameWithOwner": str(project)}}}}} if not read.get(
                "errors"
            ):
                return project
        return ""


def _exempt_issue(request: WriteRequest, exempt: tuple[int, ...], token: str) -> int | None:
    number = request.item_iid if request.item_kind == "issue" else None
    if request.issue_comment:
        read = api_get(request.endpoint, token=token)
        if isinstance(read, Mapping):
            number = comment_issue_number(read.get("issue_url"), request.project_path)
    if number is not None and number in exempt:
        item = api_get(f"repos/{request.project_path}/issues/{number}", token=token)
        if isinstance(item, Mapping) and item.get("number") == number and "pull_request" not in item:
            return number
    return None


def _rest_project(project: str, *, token: str) -> str:
    if not (path := canonical_github_repository(project)):
        return ""
    try:
        response = _request("GET", api_url(f"repos/{path}"), token=token)
        return github_repository_name(_json(response)) if response.is_success else ""
    except CommandFailedError:
        return ""


def api_write(endpoint: str, payload: object, *, method: str, token: str) -> object:
    """The one GitHub write entry: the registered forge-write guard vets, counts and records it, or withholds it."""
    guard = forge_write_hook(required=True)
    request = classify(method, endpoint, forge="github")
    project = request.project_path
    routed = True
    if request.kind == "graphql_mutation":
        try:
            thread = classify_mutation(request.forge, payload).argument
        except GraphqlRefusalError:
            # A mutation off the route table is the guard's alone: it refuses it, or admits the gated queue join.
            thread, routed = "", False
        if thread and not (project := canonical_github_repository(ReviewThread.repository(thread, token=token))):
            msg = "the review thread's repository could not be established, so nothing is written"
            raise ProjectWriteRefusedError(msg)
    elif project:
        project = _rest_project(project, token=token)
        if project:
            endpoint = with_project_ref(endpoint, project, forge=request.forge)
            request = classify(method, endpoint, forge="github")
    if routed:
        refuse_write(project, issue=lambda exempt: _exempt_issue(request, exempt, token))
    verb = "POST" if method.upper() == "GRAPHQL" else method.upper()
    url = api_url(endpoint)
    _headers(url, token)

    def send(body: object) -> httpx.Response:
        return _request(verb, url, token=token, payload=body if isinstance(body, Mapping) else None)

    response = guard.write(_GuardedClient(token), method, endpoint, payload, send)
    if not write_landed(response.status_code):
        raise call_failure([verb, url], response)
    return _json(response) if response.content else {}


def _anonymous_post(url: str) -> httpx.Response:
    try:
        response = client_for_url(url).request(
            "POST", url, headers={"Accept": "application/vnd.github+json"}, payload=None, timeout=FORGE_TIMEOUT_SECONDS
        )
    except httpx.RequestError as exc:
        raise CommandFailedError(["POST", url], 1, "", f"GitHub API: {type(exc).__name__}") from exc
    if response.is_error:
        raise call_failure(["POST", url], response)
    return response


def api_app_call(method: str, endpoint: str, payload: RawAPIDict | None, *, bearer: str) -> RawAPIDict:
    """One of the App's own calls, none a write on a repository, so none is a forge write.

    Minting an installation token and reading the App's own record take its signed JWT; exchanging a manifest's
    one-time code takes no token. Any other call, or the wrong credential for one, is withheld.
    """
    calls = ((verb, pattern, wants) for verb, pattern, wants in _APP_ENDPOINTS if verb == method)
    wants_bearer = next((wants for _verb, pattern, wants in calls if pattern.fullmatch(endpoint)), None)
    if wants_bearer is None or wants_bearer != bool(bearer):
        raise _refused()
    url = api_url(endpoint)
    answer = _json(_send(method, url, token=bearer, payload=payload) if bearer else _anonymous_post(url))
    if not isinstance(answer, dict):
        raise CommandFailedError(["POST", endpoint], 1, "", "GitHub API: no JSON object")
    return cast("RawAPIDict", answer)
