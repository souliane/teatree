"""GitLab pipeline verdict classification — the §17.4.3 GitLab half of the CI rollup.

Split out of ``ci_rollup`` (module-health extraction) so the GitLab-specific
pipeline-classification concern lives on its own: the head pipeline comes from
:func:`teatree.core.review.gitlab_head_pipeline.select_head_pipeline` (shared with the
MR listing), and ``classify_gitlab_pipeline`` maps GitLab's pipeline statuses onto the shared
green/pending/failed vocabulary plus GitLab's terminal ``skipped``, which the verdict
resolves from the project's own skipped-pipeline setting.
``ci_rollup.CodeHostQuery.gitlab_checks`` reads the verdict and the selected pipeline together.
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core.modelkit.forge_readability import CHECKS_FAILED, CHECKS_UNREADABLE, rollup_query_failed
from teatree.core.review.gitlab_head_pipeline import GitlabPipeline, select_head_pipeline

if TYPE_CHECKING:
    from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class GitLabChecks:
    status: str = CHECKS_UNREADABLE
    pipeline: GitlabPipeline | None = None


def gitlab_pipeline_checks(
    rollup: "list[RawAPIDict]",
    *,
    head_sha: str,
    slug: str,
    pr_id: int,
) -> GitLabChecks:
    if not head_sha or rollup_query_failed(rollup):
        return GitLabChecks()
    if not rollup:
        return GitLabChecks("pending")
    head = select_head_pipeline(list(rollup), head_sha, slug=slug, pr_id=pr_id)
    if head is None:
        return GitLabChecks()
    verdict = classify_gitlab_pipeline(str(head.get("status") or ""))
    if verdict == _GITLAB_PIPELINE_SKIPPED:
        verdict = _skipped_pipeline_verdict(head, slug=slug)
    return GitLabChecks(verdict, head)


def _skipped_pipeline_verdict(head: GitlabPipeline, *, slug: str) -> str:
    """GitLab's own rule: a skipped head merges only where the project counts skipped pipelines as successful."""
    allowed = head.get("allow_merge_on_skipped_pipeline")
    if allowed is True:
        return "green"
    if allowed is False:
        logger.info("merge_execution: %s's head pipeline was skipped and the project requires success", slug)
        return CHECKS_FAILED
    logger.warning("merge_execution: %s's skipped-pipeline setting is unreadable — failing closed", slug)
    return CHECKS_UNREADABLE


_GITLAB_PIPELINE_SKIPPED = "skipped"
_GITLAB_PIPELINE_GREEN_STATUSES = frozenset({"success"})
_GITLAB_PIPELINE_PENDING_STATUSES = frozenset(
    {"pending", "running", "preparing", "scheduled", "waiting_for_resource", "created", "manual"},
)


def classify_gitlab_pipeline(status: str) -> str:
    """Map a GitLab pipeline status string to ``green`` / ``pending`` / ``skipped`` / ``failed``.

    GitLab pipeline statuses (per the REST API documentation): ``created``,
    ``waiting_for_resource``, ``preparing``, ``pending``, ``running``,
    ``success``, ``failed``, ``canceled``, ``skipped``, ``manual``,
    ``scheduled``. ONLY ``success`` is green.

    ``manual`` is pending: it is blocked on a manual gate whose later (required) stages
    have not run, so classifying it green would merge on CI that has not passed
    (§17.4.3). ``skipped`` (every job excluded by ``rules:``) is terminal but never
    green, so it is its own class: nothing will ever run, and pending would hold it
    forever. ``failed`` / ``canceled`` are failed; unrecognized states are unreadable.
    """
    s = status.lower()
    if s in _GITLAB_PIPELINE_GREEN_STATUSES:
        return "green"
    if s == _GITLAB_PIPELINE_SKIPPED:
        return _GITLAB_PIPELINE_SKIPPED
    if s in _GITLAB_PIPELINE_PENDING_STATUSES:
        return "pending"
    return CHECKS_FAILED if s in {"failed", "canceled"} else CHECKS_UNREADABLE
