"""Retire reviews whose recorded obligation ended, without disturbing a live claim."""

import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from teatree.core.claim_liveness import RELEASED_CLAIM, ClaimOwner, owner_is_executing
from teatree.core.managers_task_sweeps import displaced_generation_claim_q
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.expiring_claim import release_head_claim
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import AutoReviewDispatch, MRReviewLock, PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.review_target import review_target_for_task
from teatree.git_sha import is_commit_prefix, is_full_git_sha
from teatree.utils.pr_ref import PrRef

logger = logging.getLogger(__name__)


def retire_stale_reviews() -> int:
    """Sweep before tick admission; the conditional write fences claims and renewals.

    A valid CLAIMED lease is never a candidate, even when its PR has moved on.
    An expired lease with a provably executing owner is also left alone, and so is a claim of a retired
    generation: the orphan sweep that follows in the tick re-queues it instead of failing it for good.
    """
    now = timezone.now()
    eligible = Q(status=Task.Status.PENDING) | Q(status=Task.Status.CLAIMED, lease_expires_at__lt=now)
    rows = (
        Task.objects.filter(eligible, phase="reviewing")
        .exclude(displaced_generation_claim_q())
        .select_related("ticket", "session")
    )
    retired = 0
    for task in rows:
        if owner_is_executing(ClaimOwner.of(task), task.pk, now=now):
            continue
        try:
            kind, detail = (
                (FailureKind.LEASE_EXPIRED, "review lease expired without an executing owner")
                if task.status == Task.Status.CLAIMED
                else _stale_reason(task)
            )
        except Exception:
            logger.exception("Could not revalidate reviewing task %s; leaving it alone", task.pk)
            continue
        if not kind:
            continue
        reason = f"{kind}: {detail}"
        with transaction.atomic():
            # The scan may race a claim or heartbeat; compare the exact claim generation too.
            changed = Task.objects.filter(
                eligible,
                pk=task.pk,
                status=task.status,
                claimed_at=task.claimed_at,
                lease_expires_at=task.lease_expires_at,
                owner_pid=task.owner_pid,
                owner_pid_namespace=task.owner_pid_namespace,
                owner_driving_since=task.owner_driving_since,
            ).update(status=Task.Status.FAILED, failure_kind=kind, failure_reason=reason, **RELEASED_CLAIM)
            if changed:
                TaskAttempt.objects.create(  # no-usage: a sweep reads no run's spend, so the columns stay NULL
                    task=task, ended_at=now, exit_code=1, error=reason
                )
                _retire_dispatch(task, kind=kind)
                retired += 1
    return retired


def _stale_reason(task: Task) -> tuple[str, str]:
    ticket = task.ticket
    # REVIEW_DELIVERED admits a fresh review at a new head; it is not proof this run ended.
    if ticket.state in Ticket.finished_states() and not ticket.admits_review():
        return FailureKind.ISSUE_CLOSED, f"ticket finished ({ticket.state})"
    target = review_target_for_task(task)
    # A PR the ticket merely records is not this task's own target; only a dispatch or the ticket-PR is.
    if target is None or target.bind_live_head:
        return "", ""
    recorded = PullRequest.objects.for_pr(slug=target.slug, pr_id=target.pr_id).filter(
        url=target.pr_url, state__in=(PullRequest.State.CLOSED, PullRequest.State.MERGED)
    )
    if (state := recorded.values_list("state", flat=True).first()) is not None:
        return FailureKind.SUPERSEDED, f"review merge request {state}"
    query = CodeHostQuery.for_ref(
        PrRef(slug=target.slug, pr_id=target.pr_id, host_kind=target.host_kind), url=target.pr_url
    )
    state = str(query.backend.fetch_pr_merge_state(slug=target.slug, pr_id=target.pr_id).state or "").lower()
    if state in {"closed", "merged"}:
        return FailureKind.SUPERSEDED, f"review merge request {state}"
    head = query.live_head_read()
    if (
        target.head_sha
        and not head.unreadable
        and is_full_git_sha(head.sha.strip().lower())
        and not is_commit_prefix(target.head_sha, head.sha)
    ):
        return FailureKind.HEAD_SUPERSEDED, f"review head moved from {target.head_sha} to {head.sha}"
    return "", ""


def _retire_dispatch(task: Task, *, kind: str) -> None:
    """Retire only this task's claim and its older lock, never a replacement's."""
    dispatch = task.auto_review_dispatches.order_by("-pk").first()
    if dispatch is None:
        return
    claim = AutoReviewDispatch.objects.filter(pk=dispatch.pk, state=AutoReviewDispatch.State.DISPATCHED)
    if kind == FailureKind.LEASE_EXPIRED:
        # The head is still owed a verdict; preserve the existing bounded re-arm path.
        changed = release_head_claim(
            claim,
            slug=dispatch.slug,
            pr_id=dispatch.pr_id,
            head_sha=dispatch.head_sha,
            to_state=AutoReviewDispatch.State.UNVERIFIED,
        )
    else:
        changed = claim.update(state=AutoReviewDispatch.State.SUPERSEDED, resolved_at=timezone.now())
    if changed:
        from teatree.core.models.auto_review_dispatch import LOOP_SCANNER_HOLDER

        MRReviewLock.objects.filter(
            slug=dispatch.slug,
            pr_id=dispatch.pr_id,
            holder=LOOP_SCANNER_HOLDER,
            state=MRReviewLock.State.REVIEW_DISPATCHED,
            dispatched_at__lte=dispatch.dispatched_at,
        ).update(state=MRReviewLock.State.RESOLVED, resolved_at=timezone.now())
