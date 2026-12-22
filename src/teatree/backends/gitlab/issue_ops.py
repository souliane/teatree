"""GitLab issue-lifecycle operations — create / search / fetch / close / update.

The issue concern of :class:`~teatree.backends.gitlab.client.GitLabCodeHost`, split
out of ``client.py`` in the same delegation idiom the module already uses for
:mod:`~teatree.backends.gitlab.pr_reads`, :mod:`~teatree.backends.gitlab.uploads` and
:mod:`~teatree.backends.gitlab.subissues`: the host keeps the ``CodeHostBackend``
Protocol surface and each method delegates its body to a module-level function here.

Every function takes the resolved :class:`ProjectInfo` (or ``None``) from the host, so
project resolution stays the host's job and these stay pure GitLab-API calls. The
uniform failure shape is ``{"error": ...}`` for the write/fetch paths and ``[]`` for
the search path — a caller treats "no matches" and "unresolvable project" identically.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import quote_plus, urlparse

import httpx

from teatree.backends.errors import IssueNotFoundError
from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.config.closed_projects import refuse_write, refuses_project
from teatree.core.backend_protocols import IssueResolutionSpec
from teatree.core.overlay_ownership import with_instance_labels
from teatree.types import RawAPIDict
from teatree.utils.url_slug import GitLabIssuePath


class NewIssuesRefusedError(RuntimeError):
    """The project is closed to the factory's new issues: nothing was sent to the forge."""


def _refuse_new_issues(project: ProjectInfo) -> None:
    if refuses_project(project.path_with_namespace):
        msg = f"closed to the factory: no new issue in {project.short_name}"
        raise NewIssuesRefusedError(msg)


@dataclass(frozen=True, slots=True)
class NewIssue:
    """The fields of an issue to open — the typed payload :func:`create_issue` takes."""

    repo: str
    title: str
    body: str
    labels: list[str] = field(default_factory=list)
    merge_request_to_resolve_discussions_of: int | None = None
    discussion_to_resolve: str = ""


def create_issue_resolving_threads(
    client: GitLabAPI, project: ProjectInfo | None, spec: IssueResolutionSpec
) -> RawAPIDict:
    native = NewIssue(
        repo=spec.repo,
        title=spec.title,
        body=spec.body,
        labels=list(spec.labels),
        merge_request_to_resolve_discussions_of=spec.merge_request_iid,
        discussion_to_resolve=spec.thread_id,
    )
    return create_issue(client, project, native)


def marked_labels(labels: Iterable[str]) -> RawAPIDict:
    return {"labels": ",".join(marked)} if (marked := with_instance_labels(labels)) else {}


def create_issue(client: GitLabAPI, project: ProjectInfo | None, issue: NewIssue) -> RawAPIDict:
    """Open a GitLab issue and return the created payload.

    The returned dict carries ``web_url`` (the clickable issue link) and ``iid``.
    Returns ``{"error": ...}`` when the project cannot resolve.
    """
    if project is None:
        return {"error": f"Could not resolve project: {issue.repo}"}
    _refuse_new_issues(project)
    payload: RawAPIDict = {"title": issue.title, "description": issue.body} | marked_labels(issue.labels)
    if issue.merge_request_to_resolve_discussions_of is not None:
        payload["merge_request_to_resolve_discussions_of"] = issue.merge_request_to_resolve_discussions_of
    if issue.discussion_to_resolve:
        payload["discussion_to_resolve"] = issue.discussion_to_resolve
    return client.post_json(f"projects/{project.project_id}/issues", payload) or {}


def search_open_issues(client: GitLabAPI, project: ProjectInfo | None, *, query: str) -> list[RawAPIDict]:
    """Return open issues on the project whose title/description match *query*.

    Returns an empty list when the project cannot resolve — the caller treats
    "no matches" and "unresolvable" identically.
    """
    if project is None:
        return []
    endpoint = f"projects/{project.project_id}/issues?state=opened&search={quote_plus(query)}&per_page=100"
    return client.get_json_paginated(endpoint)


def list_repo_open_issues(client: GitLabAPI, project: ProjectInfo | None) -> list[RawAPIDict]:
    """Every OPEN issue on the project, all pages — the create-dedupe landscape.

    Unlike :func:`search_open_issues` this takes no query: Rule 1 requires the
    filer to rank the whole open backlog before judging the closest 20, and a
    search term could hide a near-duplicate phrased differently.
    ``get_json_paginated`` exhausts the pages, so a backlog past the first page
    cannot read as "no candidates".

    Returns an empty list when the project cannot resolve; the facade treats an
    unresolvable repo as a hard failure rather than an empty landscape, so this
    stays a plain read.
    """
    if project is None:
        return []
    endpoint = f"projects/{project.project_id}/issues?state=opened&per_page=100"
    return client.get_json_paginated(endpoint)


def _resolve_issue_ref(client: GitLabAPI, issue_url: str) -> tuple[ProjectInfo, int] | RawAPIDict:
    """Parse *issue_url* to its ``(project, iid)``, or the uniform ``{"error": ...}`` shape.

    The one place the three URL-addressed issue operations below resolve their target,
    so an unrecognised URL and an unresolvable project produce byte-identical errors
    across fetch / close / update.
    """
    parts = GitLabIssuePath.parse(urlparse(issue_url).path)
    if parts is None:
        return {"error": f"Not a GitLab issue URL: {issue_url}"}
    path, iid = parts
    project = client.resolve_project(path)
    if project is None:
        return {"error": f"Could not resolve project: {path}"}
    return project, int(iid)


def get_issue(client: GitLabAPI, issue_url: str) -> RawAPIDict:
    """Fetch a GitLab issue from its full URL.

    Supports the canonical web format ``https://gitlab.example.com/<group>/<repo>/-/issues/<iid>``.
    Returns ``{"error": ...}`` when the URL is not a recognised GitLab issue URL or when
    the project cannot be resolved.

    Raises:
        IssueNotFoundError: when the GitLab API returns HTTP 404 (issue permanently
            deleted or never existed). Any other HTTP error (5xx) or network failure
            propagates as-is so the scanner keeps retrying it.
    """
    ref = _resolve_issue_ref(client, issue_url)
    if isinstance(ref, dict):
        return ref
    project, iid = ref
    try:
        issue = client.get_issue(project.project_id, iid)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:  # noqa: PLR2004 — HTTP status compared inline; the numeric code is self-documenting
            raise IssueNotFoundError(issue_url) from exc
        raise
    return issue if isinstance(issue, dict) else {"error": f"Issue not found: {issue_url}"}


def close_issue(client: GitLabAPI, issue_url: str) -> RawAPIDict:
    """Close a GitLab issue.

    Idempotent: ``PUT state_event=close`` is a no-op on an already-closed issue.
    Returns ``{"error": ...}`` when the URL is not a recognised GitLab issue URL or
    when the project cannot be resolved. The optional audit-trail note is posted by
    the host BEFORE this call, so this stays a single-purpose state transition.
    """
    ref = _resolve_issue_ref(client, issue_url)
    if isinstance(ref, dict):
        return ref
    project, iid = ref
    refuse_write(project.path_with_namespace, issue=iid)
    return client.put_json(f"projects/{project.project_id}/issues/{iid}", {"state_event": "close"}) or {}


def update_issue(client: GitLabAPI, issue_url: str, *, body: str) -> RawAPIDict:
    """Replace a GitLab issue's description in place.

    The dream-promote flow re-fetches the
    description, upserts a gap checkbox keyed on a stable HTML-comment marker, and
    writes the whole description back. Returns ``{"error": ...}`` when the URL is not a
    recognised GitLab issue URL or when the project cannot be resolved.
    """
    ref = _resolve_issue_ref(client, issue_url)
    if isinstance(ref, dict):
        return ref
    project, iid = ref
    refuse_write(project.path_with_namespace, issue=iid)
    return client.put_json(f"projects/{project.project_id}/issues/{iid}", {"description": body}) or {}


def edit_issue_labels(
    client: GitLabAPI, issue_url: str, *, add: tuple[str, ...], remove: tuple[str, ...]
) -> RawAPIDict:
    ref = _resolve_issue_ref(client, issue_url)
    if isinstance(ref, dict):
        return ref
    project, iid = ref
    refuse_write(project.path_with_namespace, issue=iid)
    fields = {field: ",".join(labels) for field, labels in (("add_labels", add), ("remove_labels", remove)) if labels}
    return client.put_json(f"projects/{project.project_id}/issues/{iid}", fields) or {}
