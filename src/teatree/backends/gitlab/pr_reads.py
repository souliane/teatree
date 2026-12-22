"""GitLab wave-2 read helpers — PR list/diff + repo metadata.

Free functions the :class:`~teatree.backends.gitlab.GitLabCodeHost` delegates the
wave-2 ``CodeHostBackend`` reads to, keeping the host class focused on the
Protocol surface and under the module-health LOC cap — the same split shape as
:mod:`teatree.backends.gitlab.uploads` / :mod:`teatree.backends.gitlab.subissues`.
Most unresolvable projects degrade to an empty list (list reads) or a structured
``{"error": ...}`` (``repo_metadata``). Reads used to decide whether to alert or
mention people raise instead, so an unknown repo is never mistaken for no activity.
"""

import logging
from collections.abc import Callable
from typing import cast
from urllib.parse import quote_plus, urlencode

import httpx

from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.core.backend_protocols import BackendResolutionError, DraftState
from teatree.core.intake.mr_source import same_gitlab_project
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.core.review.gitlab_head_pipeline import select_head_pipeline
from teatree.core.review.mr_ci_state import without_pipeline_evidence
from teatree.types import RawAPIDict
from teatree.utils.repo_argument import local_directory
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)


class ProjectUnresolvedError(RuntimeError):
    """A read that must not degrade to ``[]`` could not resolve its GitLab project."""


class ProjectResolution:
    @staticmethod
    def resolve_project(client: GitLabAPI, repo: str) -> ProjectInfo | None:
        directory = local_directory(repo or ".")
        if directory is not None:
            return client.resolve_project_from_remote(str(directory))
        if "/" in repo:
            return client.resolve_project(repo)
        return client.resolve_project_from_remote(".")


def list_unshipped_branches(client: GitLabAPI, project: ProjectInfo | None, *, repo: str, prefix: str) -> list[str]:
    from teatree.core.review.branch_shipped import branch_shipped

    if project is None:
        msg = f"could not resolve GitLab project for {repo!r}"
        raise ProjectUnresolvedError(msg)
    base = f"projects/{project.project_id}"
    branches = client.get_json_paginated(
        f"{base}/repository/branches?search={quote_plus('^' + prefix)}&per_page=100",
        require_list=True,
    )
    result = []
    for branch in branches:
        name = branch.get("name") if isinstance(branch, dict) else None
        merged = branch.get("merged") if isinstance(branch, dict) else None
        if not isinstance(name, str) or not isinstance(merged, bool):
            msg = f"GitLab {repo} returned an invalid branch"
            raise TypeError(msg)
        if not name.startswith(prefix) or merged:
            continue
        commits = _commits_ahead(client, base, repo=repo, target=project.default_branch, branch=name)
        if not branch_shipped(commits, lambda sha: _carried_by_a_merged_request(client, base, repo=repo, sha=sha)):
            result.append(name)
    return result


def _commits_ahead(client: GitLabAPI, base: str, *, repo: str, target: str, branch: str) -> list[tuple[str, int]]:
    comparison = client.get_json(f"{base}/repository/compare?from={quote_plus(target)}&to={quote_plus(branch)}")
    commits = comparison.get("commits") if isinstance(comparison, dict) else None
    if not isinstance(commits, list) or any(
        not isinstance(c, dict) or not isinstance(c.get("id"), str) or not isinstance(c.get("parent_ids"), list)
        for c in commits
    ):
        msg = f"GitLab {repo} returned an invalid branch comparison"
        raise TypeError(msg)
    return [(commit["id"], len(commit["parent_ids"])) for commit in commits]


def _carried_by_a_merged_request(client: GitLabAPI, base: str, *, repo: str, sha: str) -> bool:
    requests = client.get_json_paginated(f"{base}/repository/commits/{sha}/merge_requests", require_list=True)
    if any(not isinstance(request, dict) or not isinstance(request.get("state"), str) for request in requests):
        msg = f"GitLab {repo} returned an invalid merge request"
        raise TypeError(msg)
    return any(request["state"] == "merged" for request in requests)


def state_filter(state: str) -> str:
    """Map the cross-host ``open`` qualifier to GitLab's ``opened`` list filter.

    GitLab's ``merge_requests?state=`` accepts ``opened`` / ``closed`` / ``merged``
    / ``locked`` / ``all``; the cross-host tools use the ``open`` spelling, so
    only that one word needs translating. Any other value passes through verbatim.
    """
    return "opened" if state == "open" else state


def list_project_prs(client: GitLabAPI, project: ProjectInfo | None, *, state: str, author: str) -> list[RawAPIDict]:
    if project is None:
        return []
    params = ["per_page=100"]
    if state:
        params.append(f"state={state_filter(state)}")
    if author:
        params.append(f"author_username={quote_plus(author)}")
    endpoint = f"projects/{project.project_id}/merge_requests?{'&'.join(params)}"
    return client.get_json_paginated(endpoint, require_list=True)


def list_project_merged_prs_since(
    client: GitLabAPI,
    project: ProjectInfo | None,
    *,
    repo: str,
    since: str,
) -> list[RawAPIDict]:
    """MRs on *project* merged at or after ISO-8601 *since*, newest page size first.

    Unlike its sibling reads this RAISES on an unresolvable project instead of
    degrading to ``[]``: downstream an empty list means "the factory shipped
    nothing", so a failed lookup returned as empty would manufacture that alarm.
    ``updated_after`` is the only server-side time filter GitLab offers here, and an
    MR can be touched after its merge, so ``merged_at`` is re-checked client-side.
    """
    if project is None:
        msg = f"could not resolve GitLab project for {repo!r}; the merged-MR read is indeterminate, not empty"
        raise ProjectUnresolvedError(msg)
    params = f"state=merged&updated_after={quote_plus(since)}&per_page=100"
    page = client.get_json_paginated(f"projects/{project.project_id}/merge_requests?{params}")
    return [item for item in page if str(item.get("merged_at") or "") >= since]


def project_pr_diff(client: GitLabAPI, project: ProjectInfo | None, *, pr_iid: int) -> list[RawAPIDict]:
    if project is None:
        return []
    return client.get_json_paginated(
        f"projects/{project.project_id}/merge_requests/{pr_iid}/diffs?per_page=100", require_list=True
    )


def project_pr_file_diffs(client: GitLabAPI, project: ProjectInfo, *, pr_iid: int) -> dict[str, str | None]:
    changes = client.get_json(f"projects/{project.project_id}/merge_requests/{pr_iid}/changes?access_raw_diffs=true")
    entries = changes.get("changes") if isinstance(changes, dict) else None
    if not isinstance(entries, list):
        msg = f"MR !{pr_iid} changes response had no `changes` array"
        raise TypeError(msg)
    return ForgeDiff(lambda: [entry for entry in entries if isinstance(entry, dict)]).patches()


def project_engaged_reviewers(client: GitLabAPI, project: ProjectInfo | None, *, repo: str, pr_iid: int) -> list[str]:
    if project is None:
        msg = f"Could not resolve project: {repo}"
        raise ValueError(msg)
    mr = client.get_json(f"projects/{project.project_id}/merge_requests/{pr_iid}")
    reviewers = mr.get("reviewers") if isinstance(mr, dict) else None
    if not isinstance(reviewers, list):
        msg = f"Could not read requested reviewers for {repo}#{pr_iid}"
        raise TypeError(msg)
    names = list(
        dict.fromkeys(
            name for item in reviewers if isinstance(item, dict) if isinstance(name := item.get("username"), str)
        )
    )
    approved = cast("list[str]", client.get_mr_approvals(project.project_id, pr_iid).get("approved_by", []))
    for name in approved:
        if name not in names:
            names.append(name)
    return names


def repo_metadata(project: ProjectInfo | None, *, repo: str) -> RawAPIDict:
    if project is None:
        return {"error": f"Could not resolve project: {repo}"}
    return {
        "id": project.project_id,
        "path_with_namespace": project.path_with_namespace,
        "short_name": project.short_name,
        "default_branch": project.default_branch,
    }


def mr_url_for_branch(
    client: GitLabAPI,
    resolve_project: Callable[[str], ProjectInfo | None],
    *,
    repo: str,
    branch: str,
    states: tuple[str, ...] = ("opened",),
) -> str | None:
    """The first MR in *states*, in order, whose source is *branch*: the url, ``""`` for none, ``None`` for unknown.

    Read over HTTP rather than a forge CLI because the deploy image deliberately ships
    none for GitLab, so a CLI probe answered UNKNOWN for every repo inside the container
    and ``pr ensure-pr`` reported a permanent ``owed`` with no merge request created.
    Needs only the GitLab token, which that image already has.

    Fails CLOSED at every step: an empty *branch* asks nothing (an unfiltered list would
    answer with some OTHER branch's MR), an unresolvable project is UNKNOWN, and any
    transport error is UNKNOWN — never verified absence.
    """
    if not branch:
        return None
    try:
        project = resolve_project(repo)
        if project is None:
            return None
        urls = (_first_mr_url(client, project, branch=branch, state=state) for state in states)
        return next((url for url in urls if url is None or url), "")
    except Exception as exc:  # noqa: BLE001 — fail closed: an unread probe must never read as absence.
        warn_throttled(
            logger,
            f"gitlab-open-mr-probe:{repo}:{branch}",
            "GitLab open-MR probe failed for %s on %s — reporting UNKNOWN: %s",
            repo,
            branch,
            exc,
        )
        return None


# Every way the project or MR read fails; any of them reads UNKNOWN, never NOT_DRAFT.
_DRAFT_READ_FAILURES = (BackendResolutionError, httpx.HTTPError, OSError, KeyError, TypeError, ValueError)


class DraftReads:
    @staticmethod
    def state(
        client: GitLabAPI, resolve_project: Callable[[str], ProjectInfo | None], *, slug: str, pr_id: int
    ) -> DraftState:
        """The MR's tri-state draft flag; ``UNKNOWN`` whenever it could not be read, never NOT_DRAFT.

        Read over HTTP, not ``glab``: the headless deploy image ships no ``glab`` binary.
        """
        try:
            project = resolve_project(slug)
            if project is None:
                return DraftState.UNKNOWN
            mr = client.get_json(f"projects/{project.project_id}/merge_requests/{pr_id}")
        except _DRAFT_READ_FAILURES as exc:
            warn_throttled(
                logger,
                f"gitlab-draft-probe:{slug}!{pr_id}",
                "GitLab draft probe failed for %s!%s — reporting UNKNOWN: %s",
                slug,
                pr_id,
                exc,
            )
            return DraftState.UNKNOWN
        if not isinstance(mr, dict):
            return DraftState.UNKNOWN
        draft = mr.get("draft")
        if isinstance(draft, bool):
            return DraftState.DRAFT if draft else DraftState.NOT_DRAFT
        return DraftState.UNKNOWN


def _first_mr_url(client: GitLabAPI, project: ProjectInfo, *, branch: str, state: str) -> str | None:
    """The first *state* MR row's ``web_url``; ``""`` when there are none, ``None`` when unreadable.

    The request names an explicit field selector, so a row missing ``web_url`` is a
    changed output schema, never an MR with no url: reporting it as found-with-``""``
    let a fail-closed caller read an unverified open MR as verified absence.
    """
    query = urlencode({"state": state, "source_branch": branch, "per_page": 1})
    rows = client.get_json(f"projects/{project.project_id}/merge_requests?{query}")
    if not isinstance(rows, list):
        return None
    if not rows:
        return ""
    url = rows[0].get("web_url") if isinstance(rows[0], dict) else None
    if not isinstance(url, str) or not url:
        logger.warning("GitLab %s-MR probe returned a row with no web_url for %s — UNKNOWN", state, branch)
        return None
    return url


def enrich_mr_pipeline(client: GitLabAPI, mr: RawAPIDict) -> RawAPIDict:
    """Fold the pipeline of the MR's head commit into a global-listing row as ``head_pipeline``.

    Any gap — no head sha, an unreadable list, no non-train pipeline on the head — returns
    the MR without CI evidence, so a status left over from an older head cannot release the group.
    """
    mr = without_pipeline_evidence(mr)
    source = mr.get("source_project_id")
    if same_gitlab_project(mr) is False:
        try:
            project = client.resolve_project(str(source))
            if project and project.project_id == source:
                mr = {**mr, "source_project": repo_metadata(project, repo=str(source))}
        except (BackendResolutionError, httpx.HTTPError, ValueError, TypeError):
            logger.warning("Could not read the source repository of MR %s", mr.get("web_url"), exc_info=True)
    project_id = mr.get("project_id")
    iid = mr.get("iid")
    head_sha = mr.get("sha")
    if not isinstance(project_id, int) or not isinstance(iid, int) or not isinstance(head_sha, str) or not head_sha:
        return mr
    try:
        pipelines = client.get_mr_pipelines(project_id, iid)
    except (BackendResolutionError, httpx.HTTPError, ValueError) as exc:
        warn_throttled(
            logger,
            f"gitlab-mr-enrich-failed:{project_id}:{iid}",
            "could not read the pipelines of MR %s!%s — its CI stays unknown: %s",
            project_id,
            iid,
            exc,
        )
        return mr
    head = select_head_pipeline(list(pipelines), head_sha, slug=str(project_id), pr_id=iid)
    if head is None or not head.get("status"):
        return mr
    return {**mr, "head_pipeline": {**head, "web_url": head.get("web_url") or ""}}
