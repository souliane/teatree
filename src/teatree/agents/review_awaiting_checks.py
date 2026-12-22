"""A merge_safe review returned while the checks still ran waits on its attempt until they end green at that head.

The verdict is then written through the one recorder with the live result, so the refusal of a merge_safe row over
pending checks holds: nothing is recorded while the pipeline runs, is red or cannot be read. Whatever lane the review
ran in, the tick's recovery pass or a direct request for its head can record it. The wait lasts one dispatch
lifetime from the review's return. Later polls cannot extend it. Expiry leaves the reason on the attempt and
requires a fresh review. Each pass reads the oldest unchecked reviews, then those least recently polled.
"""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from teatree.agents.review_envelope_recorder import RECORDED_LANE_KEY, record_returned_review_envelope
from teatree.core.models import MergeClear, ReviewVerdict, TaskAttempt
from teatree.core.models.per_head_claim import DEFAULT_DISPATCH_TTL
from teatree.core.models.review_target import AWAITING_CHECKS_KEY
from teatree.core.review.head_workflow_runs import live_checks_at
from teatree.core.review.mr_outcome import ApprovalState, outcome_record, stamp

if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = logging.getLogger(__name__)

#: How many waiting reviews one recovery pass reads the checks of; the one read longest ago goes first.
READS_PER_PASS = 10
_READ_AT = "read_at"
REFUSED_KEY = "awaiting_checks_refused"


def record_reviews_whose_checks_ended(*, spent: Callable[[], bool] = lambda: False) -> int:
    """How many waiting reviews, of any lane, this pass recorded because their checks ended green."""
    recorded = 0
    last_read = F(f"result__{AWAITING_CHECKS_KEY}__{_READ_AT}")
    for attempt in _waiting().order_by(last_read.asc(nulls_first=True), "pk")[:READS_PER_PASS]:
        if spent():
            break
        recorded += _recorded(attempt) is not None
    return recorded


def record_review_awaiting_checks(*, slug: str, pr_id: int, head_sha: str) -> ReviewVerdict | None:
    """The verdict now recorded at *head_sha* from a review that waited on its checks, or ``None`` while it waits."""
    target = {"slug__iexact": slug, "pr_id": pr_id, "head_sha": head_sha}
    attempt = (
        _waiting()
        .filter(**{f"result__{AWAITING_CHECKS_KEY}__{key}": value for key, value in target.items()})
        .order_by("-pk")
        .first()
    )
    return _recorded(attempt) if attempt is not None else None


def _waiting() -> "QuerySet[TaskAttempt]":
    return (
        TaskAttempt.objects.effective()
        .filter(error="", result__has_key=AWAITING_CHECKS_KEY)
        .exclude(result__has_key=RECORDED_LANE_KEY)
        .select_related("task")
    )


def _recorded(attempt: TaskAttempt) -> ReviewVerdict | None:
    waits = attempt.result[AWAITING_CHECKS_KEY]
    slug, pr_id, head = str(waits["slug"]), int(waits["pr_id"]), str(waits["head_sha"])
    deadline = (attempt.ended_at or attempt.started_at) + DEFAULT_DISPATCH_TTL
    live = None
    if timezone.now() < deadline:
        live = live_checks_at(slug=slug, head_sha=head, host_kind=str(waits.get("host_kind") or "github"), pr_id=pr_id)
    with transaction.atomic():
        # The forge read runs outside the lock. A competing recorder may already have settled this exact wait.
        current = TaskAttempt.objects.select_for_update().filter(pk=attempt.pk, result=attempt.result, error="")
        if not current.exists():
            return None
        if live is None or timezone.now() >= deadline:
            reason = (
                f"The wait for CI expired at {deadline.isoformat()}. Run a fresh review for {slug}#{pr_id} at {head}."
            )
            result = dict(attempt.result)
            del result[AWAITING_CHECKS_KEY]
            result[REFUSED_KEY] = reason
            stamp(result, "approval", outcome_record(ApprovalState.NOT_ATTEMPTED, reason))
            current.update(result=result)
        elif live.status == MergeClear.VerifyResult.GREEN:
            return _record_green(attempt, slug=slug, pr_id=pr_id, head=head)
        else:
            _mark_polled(attempt)
    return None


def _mark_polled(attempt: TaskAttempt) -> None:
    waits = {**attempt.result[AWAITING_CHECKS_KEY], _READ_AT: timezone.now().isoformat()}
    TaskAttempt.objects.effective().filter(pk=attempt.pk).update(result={**attempt.result, AWAITING_CHECKS_KEY: waits})


def _record_green(attempt: TaskAttempt, *, slug: str, pr_id: int, head: str) -> ReviewVerdict | None:
    result = {key: value for key, value in attempt.result.items() if key != AWAITING_CHECKS_KEY}
    result["review_verdict"] = {**result["review_verdict"], "gh_verify_result": MergeClear.VerifyResult.GREEN}
    # No target is passed: the grades carried from the prior head and the head the review bound to resolve again.
    refusal = record_returned_review_envelope(attempt.task, result, phase=attempt.task.phase)
    if AWAITING_CHECKS_KEY in result:
        _mark_polled(attempt)
        return None
    if refusal:
        logger.warning("review of %s#%s at %s not recorded after its checks: %s", slug, pr_id, head[:12], refusal)
        result[REFUSED_KEY] = refusal
    TaskAttempt.objects.effective().filter(pk=attempt.pk).update(result=result)
    return None if refusal else ReviewVerdict.objects.speaking_verdict_at(slug=slug, pr_id=pr_id, head_sha=head)
