"""Complete a review the system already holds instead of running the model again, and record what that saved.

A review is provably redundant when a pass is already recorded at the dispatch head under the lane the run would record
under and no hold stands at that head. The lookup reuses and never refuses: a miss, or any doubt (a live-head target, no
earlier attempt to inherit the review context from), answers ``None`` and the run goes ahead. A hit leaves one attempt
row whose result carries ``reused_from`` (the attempt whose spend was avoided and whose review context the task
inherits), ``phase``, ``saved_usd`` and ``saved_tokens``;
``TaskAttempt.objects.effective().filter(result__has_key="reused_from")`` is the ledger of avoided runs.
"""

from decimal import Decimal

from django.utils import timezone

from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import ReviewVerdict, RoundMetric, Task, TaskAttempt
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.review_target import ReviewTarget, review_target_for_task
from teatree.core.models.reviewer_lanes import reviewer_lane
from teatree.core.models.task_attempt_settlement import AttemptInput, settled_or_kept
from teatree.core.models.task_claim import atomic_after_checkout_exit

REUSED_OUTCOME = "reused"


def reusable_attempt(task: Task, *, phase: str) -> TaskAttempt | None:
    if normalize_phase(phase) not in ENVELOPE_VERDICT_PHASES:
        return None
    target = review_target_for_task(task)
    if target is None or target.bind_live_head or not is_commit_sha(target.head_sha):
        return None
    if (passed := _pass_in_lane(target)) is None:
        return None
    source = _source_attempt(target.head_sha)
    if source is None or not isinstance(source.result.get("review_context"), dict):
        return None
    return _complete_as_reused(task, target, source, phase=phase, concluding=passed)


def _pass_in_lane(target: ReviewTarget) -> ReviewVerdict | None:
    lane = reviewer_lane(target.assigned_reviewer_identity())
    verdicts = ReviewVerdict.objects
    at_head = verdicts.verdicts_at(slug=target.slug, pr_id=target.pr_id, head_sha=target.head_sha)
    # A hold clears only through a later pass that answers it, so no pass in the lane answers a hold still standing.
    if verdicts.unreconciled_holds_at(slug=target.slug, pr_id=target.pr_id, head_sha=target.head_sha, at_head=at_head):
        return None
    return next((v for v in at_head if v.is_merge_safe() and reviewer_lane(v.reviewer_identity) == lane), None)


def _source_attempt(head: str) -> TaskAttempt | None:
    return (
        TaskAttempt.objects.effective()
        .filter(error="", result__review_verdict__reviewed_sha=head)
        .exclude(result__has_key="reused_from")
        .order_by("-pk")
        .first()
    )


def _spend(attempt: TaskAttempt) -> tuple[float | None, int | None]:
    tokens = (attempt.input_tokens, attempt.output_tokens, attempt.cache_read_tokens, attempt.cache_write_tokens)
    cost = attempt.cost_usd
    return (float(cost) if isinstance(cost, Decimal | float | int) else None), sum(t or 0 for t in tokens)


def _complete_as_reused(
    task: Task, target: ReviewTarget, source: TaskAttempt, *, phase: str, concluding: ReviewVerdict
) -> TaskAttempt:
    saved_usd, saved_tokens = _spend(source)
    context = source.result["review_context"]
    result = {
        "reused_from": source.pk,
        "phase": normalize_phase(phase),
        "saved_usd": saved_usd,
        "saved_tokens": saved_tokens,
    }

    def reuse() -> TaskAttempt:
        with atomic_after_checkout_exit(task):
            task.ticket.record_review_context(
                str(context.get("work_item", "")), context.get("documents", []), str(context.get("analysis", ""))
            )
            attempt = TaskAttempt.objects.create(  # no-usage: a reused review ran no turn; the saving is in result
                task=task, ended_at=timezone.now(), exit_code=0, result=result
            )
            concluding.conclude_review(lock_holder=target.lock_holder)
            RoundMetric.objects.settle(
                kind=RoundMetric.Kind.REVIEW,
                ticket=resolve_gated_ticket(slug=target.slug, pr_id=target.pr_id) or task.ticket,
                subject=target.head_sha,
                outcome=REUSED_OUTCOME,
            )
            task.complete(result_artifact_path="")
        return attempt

    details = AttemptInput(artifact_path="", exit_code=0, error="", result=result, usage_unknown=False)
    return settled_or_kept(task, details, reuse)
