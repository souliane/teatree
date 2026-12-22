"""What a started ticket's next phase is, how its attempts went, and how to schedule it."""

import datetime as dt
from functools import partial

from django.db import transaction
from django.db.models import Max
from django_fsm import can_proceed

from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.modelkit.failure_stalls import stall_fingerprints, stall_kinds
from teatree.core.modelkit.phases import normalize_phase, phase_spellings
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.failure_not_work import is_capacity_or_interruption
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.core.models.phase_landing import phase_landing_evidence
from teatree.core.models.review_target import review_target_for_ticket
from teatree.core.models.stall_escalation import stall_facts
from teatree.core.models.task_repair_queries import in_review_window, ticket_phase_iterations
from teatree.core.models.ticket_external_review import (
    ReviewDeclined,
    reviewer_dispatch_decline,
    reviewer_phase_admission_decline,
    schedule_external_review,
)
from teatree.core.models.usage_window_state import CHECKPOINT_PARKED_PREFIX, LIMIT_PARKED_PREFIX
from teatree.core.repair_loop import (
    IterationStalled,
    MaxIterationsExceeded,
    RepairHalt,
    adjacent_work_attempts,
    requeue_verdict,
)
from teatree.started_tickets.review_preflight import preread_pr_state
from teatree.utils.url_slug import pr_ref_from_url

STATE_PHASE: dict[str, str] = {
    Ticket.State.WORK_STARTED: "planning",
    Ticket.State.PLAN_RECORDED: "coding",
    Ticket.State.CODED: "testing",
    Ticket.State.TESTED: "reviewing",
    Ticket.State.SELF_REVIEWED: "shipping",
}

IN_REVIEW = (Ticket.State.PR_OPENED, Ticket.State.REVIEW_REQUESTED)

_FAILED_OUTCOMES = frozenset({TaskAttempt.Outcome.REFUSAL, TaskAttempt.Outcome.CRASH})


def implied_phase(ticket: Ticket) -> str | None:
    """The author state's phase, or the phase a reviewer ticket's newest task ran."""
    if ticket.role != Ticket.Role.REVIEWER:
        return "e2e" if ticket.state in IN_REVIEW and ticket.owed_e2e_head() else STATE_PHASE.get(ticket.state)
    newest = ticket.newest_task()
    return (newest.phase if newest else "") or None


def phase_attempts(ticket: Ticket, phase: str, *, since: dt.datetime | None = None) -> list[TaskAttempt]:
    """Work attempts of *phase*, oldest first; parks, exhaustion, a spent credential and killed runs never count."""
    attempts = in_review_window(
        TaskAttempt.objects.effective()
        .filter(task__ticket_id=ticket.pk, task__phase__in=phase_spellings(normalize_phase(phase)))
        .exclude(error__startswith=LIMIT_PARKED_PREFIX)
        .exclude(error__startswith=CHECKPOINT_PARKED_PREFIX)
        .select_related("task")
        .order_by("pk"),
        ticket,
        phase,
    )
    if since is not None:
        attempts = attempts.filter(started_at__gt=since)
    return [attempt for attempt in attempts if not is_capacity_or_interruption(attempt.error)]


def halt_reason(
    ticket: Ticket, attempts: list[TaskAttempt], phase: str, *, since: dt.datetime | None = None
) -> RepairHalt | None:
    """Use the repair ledger for the cap and the observation window for stall adjacency."""
    work = ticket_phase_iterations(ticket.pk, phase, since=since)
    last_two = adjacent_work_attempts(work, attempts)
    try:
        requeue_verdict(
            ticket_id=ticket.pk,
            phase=normalize_phase(phase),
            iteration_count=len(work),
            last_two_fingerprints=stall_fingerprints((a.failure_kind, a.error_fingerprint) for a in last_two),
            last_two_deterministic_kinds=stall_kinds(a.failure_kind for a in last_two),
            ticket=ticket,
            stall_facts=partial(stall_facts, attempts),
        )
    except (MaxIterationsExceeded, IterationStalled) as exc:
        return exc.halt
    return None


def is_failing(ticket: Ticket, attempts: list[TaskAttempt], phase: str) -> bool:
    """The newest attempt failed, its output never landed, and a retry could be answered."""
    if not attempts or attempts[-1].outcome not in _FAILED_OUTCOMES:
        return False
    latest = attempts[-1]
    landed = phase_landing_evidence(latest.task, trust_phase_artifact=latest.failure_kind == FailureKind.LEASE_LOST)
    return not landed and not is_headless_review(ticket, phase)


def is_headless_review(ticket: Ticket, phase: str) -> bool:
    """A reviewer ticket whose PR has no recorded head: core refuses to dispatch a review that could bind to no tree."""
    return (
        ticket.role == Ticket.Role.REVIEWER
        and normalize_phase(phase) == "reviewing"
        and (target := review_target_for_ticket(ticket)) is not None
        and not target.head_sha
    )


def rearming_claim(ticket: Ticket) -> AutoReviewDispatch | None:
    """The review claim the own-MR merge scanner can still re-arm, while the ticket's PR has a live row."""
    ref = pr_ref_from_url(ticket.issue_url)
    if ref is None or not PullRequest.objects.live().for_pr(slug=ref.slug, pr_id=ref.pr_id).exists():
        return None
    claim = AutoReviewDispatch.objects.filter(slug__iexact=ref.slug, pr_id=ref.pr_id).order_by("-pk").first()
    rearms = (
        claim is not None
        and claim.state == AutoReviewDispatch.State.DISPATCHED
        and claim.attempts < MAX_DISPATCH_ATTEMPTS
    )
    return claim if rearms else None


def last_activity(ticket: Ticket) -> dt.datetime | None:
    """The newest attempt start, else the newest transition — core's stale-scanner signal."""
    started = ticket.tasks.aggregate(ts=Max("attempts__started_at"))["ts"]
    if started is not None:
        return started
    return ticket.transitions.aggregate(ts=Max("created_at"))["ts"]


def schedule(ticket: Ticket, phase: str) -> Task | None:
    """Mint *phase* through the seam that owns it; ``None`` when a reviewer ticket owes no run or none is recordable."""
    if ticket.role != Ticket.Role.REVIEWER:
        return _schedule_author(ticket)
    if normalize_phase(phase) == "reviewing":
        if is_headless_review(ticket, phase):
            _declined(ticket)  # retires the ticket once its PR settled
            return None
        result = schedule_external_review(ticket, pr_state=preread_pr_state(ticket))
        return None if isinstance(result, ReviewDeclined) else result
    if _declined(ticket) is not None:
        return None
    with transaction.atomic():
        if reviewer_phase_admission_decline(ticket) is not None:
            return None
        return create_phase_task(ticket, phase=phase, agent_id=phase, reason=f"Re-dispatch — {phase} on {ticket}")


def reviewer_settled(ticket: Ticket) -> bool:
    return ticket.role == Ticket.Role.REVIEWER and _declined(ticket) is ReviewDeclined.RETIRED


def _declined(ticket: Ticket) -> ReviewDeclined | None:
    return reviewer_dispatch_decline(ticket, pr_state=preread_pr_state(ticket))


def _schedule_author(ticket: Ticket) -> Task | None:
    if ticket.state == Ticket.State.WORK_STARTED:
        return ticket.schedule_planning()
    if ticket.state == Ticket.State.PLAN_RECORDED:
        return ticket.schedule_planned_work()
    if ticket.state == Ticket.State.CODED:
        return ticket.schedule_testing()
    if ticket.state == Ticket.State.TESTED:
        return _schedule_tested(ticket)
    if ticket.state in IN_REVIEW:
        return ticket.schedule_e2e_after_ship(failed_counts=False)
    return ticket.schedule_shipping()


def _schedule_tested(ticket: Ticket) -> Task | None:
    """A TESTED ticket owes a retest once its head moved, then its e2e once per head, else its self-review."""
    if can_proceed(ticket.retest_after_new_head):
        return _retest(ticket)
    with ticket.read_git_before_scheduling(), transaction.atomic():
        return ticket.schedule_after_testing(failed_counts=False)


def _retest(ticket: Ticket) -> Task:
    with transaction.atomic():
        ticket.retest_after_new_head()
        ticket.save()
    return ticket.tasks.filter(phase__in=phase_spellings("testing")).latest("pk")
