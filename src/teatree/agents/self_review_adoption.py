"""Adopt an author ticket's merge_safe pre-open self-review as the review of the pull request it opened.

The pre-open review judged the exact tree the pull request carries, with the maker's context stripped and the rubric
graded in full, so a second review of that head only buys a second sample. Adoption writes the verdict the review
would have written had the pull request existed, through the one recorder, under a lane of its own
(:func:`~teatree.core.models.reviewer_lanes.pre_open_reviewer_identity`). A run is counted once: one the recorder
already wrote under a lane (it carries ``RECORDED_LANE_KEY``) is never adopted, and neither is one that ended after the
pull request was recorded. It never adopts over a standing hold or a review in flight, and a refusal leaves everything
as it was so the caller arms the cold review it would have armed.
"""

import logging
from datetime import datetime

from django.db.models import Min

from teatree.agents.result_schema_review import review_verdict_of
from teatree.agents.review_awaiting_checks import record_review_awaiting_checks
from teatree.agents.review_envelope_recorder import RECORDED_LANE_KEY, record_returned_review_envelope
from teatree.agents.review_nit_policy import normalize_review_envelope
from teatree.core.models import MRReviewLock, PullRequest, ReviewVerdict, TaskAttempt, Ticket
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.review_target import ReviewTarget
from teatree.core.models.reviewer_lanes import pre_open_reviewer_identity, reviewer_lane
from teatree.core.models.self_review import SelfReview
from teatree.core.worktree.branch_owner import worktree_repo_slug
from teatree.utils.pr_ref import PrRef

logger = logging.getLogger(__name__)


def adopt_self_review(ticket: Ticket, ref: PrRef, head: str, *, pr_url: str) -> ReviewVerdict | None:
    """The verdict now recorded at *head* from a stored review: the pre-open self-review, else one that waited on CI."""
    if (attempt := _adoptable_attempt(ticket, ref, head)) is None:
        return record_review_awaiting_checks(slug=ref.slug, pr_id=ref.pr_id, head_sha=head)
    envelope = normalize_review_envelope(
        {
            **attempt.result["review_verdict"],
            "reviewed_sha": head,
            "reviewer_identity": pre_open_reviewer_identity(ref.pr_id),
            "gh_verify_result": "green",
        },
        opened=False,
    )
    if review_verdict_of(envelope) != ReviewVerdict.Verdict.MERGE_SAFE:
        return None
    target = ReviewTarget(
        slug=ref.slug, pr_id=ref.pr_id, head_sha=head, claim_head_sha=head, host_kind=ref.host_kind, pr_url=pr_url
    )
    result = {**attempt.result, "review_verdict": envelope}
    if error := record_returned_review_envelope(attempt.task, result, phase="reviewing", target=target):
        logger.warning("self-review of ticket %s not adopted at %s: %s", ticket.pk, head[:12], error)
        return None
    return _recorded_pre_open_review(ref, head)


def _adoptable_attempt(ticket: Ticket, ref: PrRef, head: str) -> TaskAttempt | None:
    if not _may_adopt_at(ticket, ref, head) or (opened_at := _opened_at(ticket, ref)) is None:
        return None
    review = SelfReview.newest_at(ticket, head, repo=_checkout_repo(ticket, ref.slug) or ref.slug)
    if review is None or review.verdict != ReviewVerdict.Verdict.MERGE_SAFE:
        return None
    attempt = (
        TaskAttempt.objects.effective()
        .filter(task_id=review.task_pk, error="", result__has_key="review_verdict")
        .select_related("task")
        .order_by("-pk")
        .first()
    )
    ran_before_open = (
        attempt is not None
        and isinstance(attempt.result, dict)
        and RECORDED_LANE_KEY not in attempt.result
        and attempt.ended_at is not None
        and attempt.ended_at < opened_at
    )
    return attempt if ran_before_open else None


def _may_adopt_at(ticket: Ticket, ref: PrRef, head: str) -> bool:
    return (
        ticket.role == Ticket.Role.AUTHOR
        and is_commit_sha(head)
        and not MRReviewLock.active_lock_for(slug=ref.slug, pr_id=ref.pr_id)
        and not ReviewVerdict.objects.unreconciled_holds_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=head)
        and _recorded_pre_open_review(ref, head) is None
    )


def _opened_at(ticket: Ticket, ref: PrRef) -> datetime | None:
    rows = PullRequest.objects.for_pr(slug=ref.slug, pr_id=ref.pr_id).filter(ticket=ticket)
    return rows.aggregate(opened=Min("create_verified_at"))["opened"]


def _recorded_pre_open_review(ref: PrRef, head: str) -> ReviewVerdict | None:
    lane = reviewer_lane(pre_open_reviewer_identity(ref.pr_id))
    at_head = ReviewVerdict.objects.verdicts_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=head)
    return next((verdict for verdict in at_head if reviewer_lane(verdict.reviewer_identity) == lane), None)


def _checkout_repo(ticket: Ticket, slug: str) -> str:
    return next(
        (
            row.repo_path
            for row in ticket.worktrees.order_by("pk")
            if worktree_repo_slug(row).casefold() == slug.casefold()
        ),
        "",
    )
