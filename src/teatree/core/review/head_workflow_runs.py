"""The live CI read at ONE head: a GitLab merge request's head pipeline, a GitHub pull request's required checks.

The authoritative surface for "was anything actually red at this commit?" is the pipeline
of that exact head SHA, not a tally. A naive read that reported a green which is not green
would make the refusal it feeds CONFIDENTLY wrong rather than merely unverified.

:meth:`~teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status` is deliberately
NOT reused. It answers a different question at a different commit: it is scoped to the
merge request's CURRENT head, and the reviewed tree may have moved.

Eventual consistency runs in the direction that looks like success — the pipeline may not
exist yet at a head whose CI is about to go red — so "no pipeline at all" is UNREADABLE,
never green.
"""

import logging
from typing import TYPE_CHECKING

from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED, rollup_query_failed
from teatree.core.merge.github_checks import github_checks_verdict
from teatree.core.modelkit.forge_readability import LiveChecksRead
from teatree.core.models import MergeClear
from teatree.core.review.gitlab_head_pipeline import select_head_pipeline
from teatree.utils.forge import unsupported_forge
from teatree.utils.pr_ref import PrRef

if TYPE_CHECKING:
    from teatree.core.merge.ci_rollup import CodeHostQuery

logger = logging.getLogger(__name__)


#: Statuses of a head whose CI has not finished; ``canceled`` and ``skipped`` carry no verdict.
_GITLAB_PENDING_STATUSES = frozenset(
    {"created", "pending", "running", "preparing", "waiting_for_resource", "scheduled"}
)


def _query_for(ref: PrRef) -> "CodeHostQuery":
    from teatree.core.merge.ci_rollup import CodeHostQuery

    return CodeHostQuery.for_ref(ref)


def _gitlab_live_checks_at(*, slug: str, pr_id: int, head_sha: str) -> LiveChecksRead:
    try:
        query = _query_for(PrRef(slug=slug, pr_id=pr_id, host_kind="gitlab"))
        rollup = query.backend.fetch_required_checks_rollup(slug=slug, pr_id=pr_id)
    except Exception:
        logger.warning("head_workflow_runs: could not read the GitLab pipelines of %s!%d", slug, pr_id, exc_info=True)
        rollup = [ROLLUP_QUERY_FAILED]
    if rollup_query_failed(rollup):
        return LiveChecksRead.unreadable("the merge request's pipelines could not be read")
    head = select_head_pipeline(list(rollup), head_sha, slug=slug, pr_id=pr_id)
    if head is None:
        return LiveChecksRead.unreadable("the forge reported no pipeline for this head")
    status = str(head.get("status") or "").lower()
    detail = f"head pipeline {head.get('id')} is {status or 'without a status'}"
    if status == "success":
        return LiveChecksRead(status=MergeClear.VerifyResult.GREEN.value, detail=detail)
    if status == "failed":
        return LiveChecksRead(status=MergeClear.VerifyResult.FAILED.value, detail=detail)
    if status in _GITLAB_PENDING_STATUSES:
        return LiveChecksRead(status=MergeClear.VerifyResult.PENDING.value, detail=detail)
    return LiveChecksRead.unreadable(f"{detail} — neither red nor green")


_GITHUB_VERDICTS = {
    "green": MergeClear.VerifyResult.GREEN.value,
    "failed": MergeClear.VerifyResult.FAILED.value,
    "pending": MergeClear.VerifyResult.PENDING.value,
}


def _github_live_checks_at(*, slug: str, pr_id: int, head_sha: str) -> LiveChecksRead:
    try:
        query = _query_for(PrRef(slug=slug, pr_id=pr_id, host_kind="github"))
        live_head = query.live_head_sha()
        rollup = query.backend.fetch_required_checks_rollup(slug=slug, pr_id=pr_id)
    except Exception:
        logger.warning("head_workflow_runs: could not read the GitHub checks of %s#%d", slug, pr_id, exc_info=True)
        return LiveChecksRead.unreadable("the pull request's checks could not be read")
    if live_head != head_sha:
        return LiveChecksRead.unreadable("the pull request's head is no longer the head that was read")
    if rollup_query_failed(rollup):
        return LiveChecksRead.unreadable("the pull request's required checks could not be read")
    verdict = github_checks_verdict(list(rollup))
    return LiveChecksRead(status=_GITHUB_VERDICTS[verdict], detail=f"required checks at the head are {verdict}")


def live_checks_at(*, slug: str, head_sha: str, host_kind: str = "gitlab", pr_id: int = 0) -> LiveChecksRead:
    """Read CI at *head_sha* on *slug*; every failure to read is UNREADABLE, never a verdict.

    Satisfies :class:`~teatree.core.modelkit.forge_readability.LiveChecksProbe`. A GitLab merge request
    (*pr_id* required) is read off its head pipeline through the merge gate's forge route. A forge that
    A GitHub pull request is read off its required checks, and only while *head_sha* is still its head. A forge that
    cannot be read reads unreadable, which is the honest answer: this probe can corroborate a red, never
    refute one.
    """
    if host_kind == "gitlab":
        return _gitlab_live_checks_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
    if host_kind == "github":
        return _github_live_checks_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
    return LiveChecksRead.unreadable(unsupported_forge(host_kind, "reading CI at a head"))


__all__ = ["live_checks_at"]
