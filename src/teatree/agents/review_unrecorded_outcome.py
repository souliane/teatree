"""Record a review run whose result did not produce a durable verdict."""

from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.review_target import (
    review_awaits_checks,
    review_completion_refusal,
    review_target_for_task,
    verdict_at,
)
from teatree.core.models.review_verdict import ReviewEvidenceGap, ReviewVerdict


class ReviewOutcomeUnbindableError(Exception):
    pass


def record_unrecorded_review_outcome(task: Task, *, phase: str) -> ReviewVerdict | None:
    if normalize_phase(phase or task.phase) not in VERDICT_REVIEW_PHASES:
        return None
    if (
        task.review_skipped()
        or task.attempts.effective()
        .filter(error="", result__needs_user_input=True)
        .exclude(result__user_input_reason="")
        .exists()
        or review_awaits_checks(task)
    ):
        return None
    target = review_target_for_task(task)
    existing = verdict_at(target) if target is not None else None
    if target is not None and existing is not None and existing.is_unrecorded_attempt():
        existing.conclude_review(lock_holder=target.lock_holder)
        if target.claim_head_sha != target.head_sha:
            target.armed_by.mark_unverified(slug=target.slug, pr_id=target.pr_id, head_sha=target.claim_head_sha)
        return existing
    if not review_completion_refusal(task):
        return None
    if target is None or not is_commit_sha(target.head_sha):
        message = "review target has no bindable head"
        raise ReviewOutcomeUnbindableError(message)
    recorded = ReviewVerdict.record(
        slug=target.slug,
        pr_id=target.pr_id,
        reviewed_sha=target.head_sha,
        verdict=ReviewVerdict.Verdict.UNVERIFIED,
        reviewer_identity=target.assigned_reviewer_identity(),
        evidence_gaps=[ReviewEvidenceGap.REVIEW_UNRECORDED],
        gh_verify_result="pending",
        ticket=task.ticket,
        lock_holder=target.lock_holder,
    )
    if target.claim_head_sha != target.head_sha:
        target.armed_by.mark_unverified(slug=target.slug, pr_id=target.pr_id, head_sha=target.claim_head_sha)
    return recorded
