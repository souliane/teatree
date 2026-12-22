import logging

import httpx

from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.backends.gitlab.issue_ops import marked_labels
from teatree.config.closed_projects import ProjectWriteRefusedError, refuse_write
from teatree.core.backend_protocols import BackendResolutionError, PullRequestSpec
from teatree.types import RawAPIDict
from teatree.utils.gitlab_project_path import read_project_path

logger = logging.getLogger(__name__)


def create_pr(client: GitLabAPI, project: ProjectInfo, spec: PullRequestSpec) -> RawAPIDict:
    payload: RawAPIDict = {
        "source_branch": spec.branch,
        "target_branch": spec.target_branch or project.default_branch,
        "title": spec.title,
        "description": spec.description,
        **marked_labels(spec.labels),
    }
    if spec.assignee:
        payload["assignee_username"] = spec.assignee
    if reviewer_ids := _reviewer_ids(client, spec.reviewers):
        payload["reviewer_ids"] = reviewer_ids
    if spec.draft and not spec.title.startswith("Draft:"):
        payload["title"] = f"Draft: {spec.title}"

    ref = str(project.project_id)
    reason = f"GitLab project {ref} could not be resolved to a path"
    try:
        path = read_project_path(ref, client.get_json)
    except (httpx.HTTPError, BackendResolutionError, ValueError) as exc:
        raise ProjectWriteRefusedError(reason) from exc
    if not path:
        raise ProjectWriteRefusedError(reason)
    refuse_write(path)
    return client.post_json(f"projects/{ref}/merge_requests", payload) or {}


def _reviewer_ids(client: GitLabAPI, usernames: list[str]) -> list[int]:
    resolved = {name: client.resolve_user_id_by_username(name) for name in usernames}
    reviewer_ids = [user_id for user_id in resolved.values() if user_id]
    if unresolved := [name for name, user_id in resolved.items() if not user_id]:
        logger.warning(
            "pr_auto_reviewers: %s did not resolve to a GitLab user — opening the MR with "
            "%d of %d configured reviewer(s). Fix the username in the overlay's "
            "pr_auto_reviewers, then run `t3 <overlay> review apply-reviewer-policy`.",
            ", ".join(repr(name) for name in unresolved),
            len(reviewer_ids),
            len(resolved),
        )
    return reviewer_ids
