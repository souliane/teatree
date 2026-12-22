"""Schedule a reviewing task for a reviewer-role ticket (external PR).

Reviewer-role tickets represent PRs the user is requested to review in someone
else's repo — they have no implementation/test/ship phases. After the review
task completes, the ticket short-circuits to the reviewer terminal
``REVIEW_DELIVERED`` via ``mark_reviewed_externally`` (never ``DELIVERED``, which
means author work merged to main).

Lives in its own module (not on ``Ticket``) to keep the model's public-method
count and LOC under the project's module-health cap; semantically it is a
sibling of ``ticket.schedule_coding`` and friends. Unlike ``ticket.py`` this
module is never imported during Django model registration, so it can import the
sibling models at top level without the intra-package import cycle ``ticket.py``
must dodge with function-scoped imports.

Every reviewer mint first passes :func:`reviewer_dispatch_decline`: a review is owed
only while the ticket's state can still advance and the forge confirms the PR is OPEN.
It then passes the admission of an automatic colleague review
(:mod:`~teatree.core.models.ticket_review_admission`): the forge and Slack reads happen before
the write window opens, and only the database decision shares the window with the task creation.
"""

import logging
from collections.abc import Collection
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from django.db import transaction
from django.db.models import Exists, F, Func, OuterRef, Q, QuerySet, TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import Exact, In
from django_fsm import can_proceed

from teatree.core.modelkit import gate_registry
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.modelkit.review_origin import classed_as_colleague_request
from teatree.core.modelkit.review_state import (
    armed_head_undischarged,
    review_window_after,
    reviewed_head,
    reviewed_head_sql,
)
from teatree.core.modelkit.task_failure_taxonomy import unparked
from teatree.core.models.errors import InvalidTransitionError, TaskMintRefusedError
from teatree.core.models.newest_task import newest_of_its_ticket
from teatree.core.models.review_target import REVIEW_RUN_HEAD_KEY, review_target_for_task
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_review_admission import (
    SKIP_REASON_KEY,
    UNREADABLE_REASON,
    read_admission_facts,
    record_review_skip,
    review_admission_declined,
)

if TYPE_CHECKING:
    from teatree.core.models.task_mint_result import MintResult

logger = logging.getLogger(__name__)

REVIEW_PHASE = "reviewing"
_DELIVERED = Ticket.State.REVIEW_DELIVERED

# PrOpenState values: the model layer cannot import backend_protocols.
_PR_OPEN = "open"
_SETTLED_PR_STATES = frozenset({"merged", "closed"})


class ReviewDeclined(StrEnum):
    PR_STATE_UNKNOWN = "pr_state_unknown"
    NOTHING_OWED = "nothing_owed"
    RETIRED = "retired"


def schedule_external_review(
    ticket: Ticket,
    *,
    parent_task: Task | None = None,
    pr_state: str | None = None,
    head_sha: str = "",
    reason: str = "",
) -> Task | ReviewDeclined:
    """Mint (or reuse) the reviewing Task for a reviewer-role *ticket*, or say why none is owed.

    *head_sha* is recorded as the head the review is aimed at only when a task is returned, and a minted
    task's head shares its savepoint, so a declined or refused mint leaves the head unrecorded and the
    scanner offers it again.

    Idempotent in its side effects, the same contract
    :func:`~teatree.core.factory.phase_task_mint.create_phase_task` holds and keyed on
    the same lock: an in-flight sibling is RETURNED rather than raced. A caller's own
    "no active task" pre-check is a read-then-write: two dispatchers (the FSM scheduler
    and the stuck-ticket repair sweep) could both observe none and give the ticket two
    reviewers. Checking BEFORE the ``Session`` is created is what keeps a deduped call
    from orphaning a session row.
    """
    if ticket.role != Ticket.Role.REVIEWER:
        msg = f"schedule_external_review requires role=reviewer (got role={ticket.role!r})"
        raise InvalidTransitionError(msg)
    in_flight = _in_flight_review(ticket)
    if in_flight is not None:
        ticket.rearm_review_at(head_sha)
        return in_flight
    decline = reviewer_dispatch_decline(ticket, pr_state=pr_state)
    if decline is not None:
        return decline
    facts = read_admission_facts(ticket)
    with transaction.atomic():
        if _in_flight_review(ticket) is None and review_admission_declined(ticket, facts, head_sha=head_sha):
            return ReviewDeclined.PR_STATE_UNKNOWN
        try:
            with transaction.atomic():
                ticket.admit_review_at(head_sha)
                candidate = Task(
                    ticket=ticket,
                    phase=REVIEW_PHASE,
                    execution_reason=reason or f"Auto-scheduled external review — review {ticket.issue_url}",
                    parent_task=parent_task,
                )
                minted = gate_registry.get_resolver("mint_task")(
                    candidate,
                    open_session=lambda: Session.objects.create(ticket=ticket, agent_id="external-review"),
                )
        except TaskMintRefusedError as refusal:
            ticket.refresh_from_db(fields=["extra"])
            record_review_skip(ticket, str(refusal))
            return ReviewDeclined.NOTHING_OWED
        return cast("MintResult", minted).task


def reviewer_phase_admission_decline(ticket: Ticket) -> ReviewDeclined | None:
    """The admission for a reviewer phase minted without :func:`schedule_external_review` (a repair re-dispatch).

    Same rules and same answer as the review mint, for a ticket the admission let in: an own merge request,
    a review enqueued by hand and a ticket from before the admission keep their repairs. The caller opens
    one write window around this call and the task creation, so the count and the task it counts cannot be
    split by another admission, and reads the facts before that window
    (:func:`~teatree.core.models.ticket_review_admission.preread_admission_facts`).
    """
    if not classed_as_colleague_request(ticket.extra):
        return None
    if review_admission_declined(ticket, read_admission_facts(ticket)):
        return ReviewDeclined.PR_STATE_UNKNOWN
    return None


def read_review_pr_state(ticket: Ticket) -> str | None:
    return str(get_resolver("pr_open_state")(ticket)) if ticket.admits_review() else None


def reviewer_dispatch_decline(ticket: Ticket, *, pr_state: str | None = None) -> ReviewDeclined | None:
    """Why no review task may be minted for reviewer *ticket* now, or ``None`` when one is owed.

    Cheapest first: a state a finished review cannot advance never reaches the forge, and
    the forge is read exactly once. A PR the forge cannot confirm OPEN fails closed.
    """
    if not ticket.admits_review():
        if ticket.state not in Ticket.State.values:
            logger.warning("Reviewer ticket %s is in unknown state %r — no review minted", ticket.pk, ticket.state)
        return ReviewDeclined.NOTHING_OWED
    pr_state = pr_state if pr_state is not None else read_review_pr_state(ticket)
    if pr_state in _SETTLED_PR_STATES:
        record_review_skip(ticket, pr_state)
        return ReviewDeclined.RETIRED if _retire(ticket, pr_state) else ReviewDeclined.NOTHING_OWED
    if pr_state != _PR_OPEN:
        record_review_skip(ticket, UNREADABLE_REASON)
        return ReviewDeclined.PR_STATE_UNKNOWN
    return None


def settled_reviews() -> Q:
    """SQL for a reviewer ticket whose merge request the factory last found merged or closed."""
    reason = Coalesce(KeyTextTransform(SKIP_REASON_KEY, "extra"), Value(""), output_field=TextField())
    return Q(role=Ticket.Role.REVIEWER) & Q(In(reason, sorted(_SETTLED_PR_STATES)))


def record_settled_reviews(url: str, pr_state: str, *, ticket_id: int | None = None) -> None:
    if pr_state not in _SETTLED_PR_STATES:
        return
    tickets = Ticket.objects.filter(role=Ticket.Role.REVIEWER, issue_url__iexact=url)
    if ticket_id is not None:
        tickets = tickets.filter(pk=ticket_id)
    for ticket in tickets:
        record_review_skip(ticket, pr_state)


def reviewer_candidates() -> Q:
    """Reviewer tickets nothing shipped for, and delivered ones :func:`live_tickets` keeps while a review is owed."""
    return Q(role=Ticket.Role.REVIEWER, state__in=Ticket.pre_ship_states() | {_DELIVERED})


def live_tickets(tickets: QuerySet[Ticket], *, settled: Collection[str] = ()) -> list[Ticket]:
    """*tickets* outside *settled*; a delivered one while its newest task is a failed review a push re-armed.

    Whichever head that run judged: the armed head is unreviewed, so a stuck sweep mints a review of it.
    """
    owed_newest = Task.objects.filter(_rearmed_failed_reviews(), newest_of_its_ticket(), ticket=OuterRef("pk"))
    return list(
        tickets.exclude(state__in=set(settled) - {_DELIVERED}).filter(~Q(state=_DELIVERED) | Q(Exists(owed_newest)))
    )


def live_failed_tasks(failed: QuerySet[Task], *, settled: Collection[str] = ()) -> list[Task]:
    """*failed* whose ticket is outside *settled*; on a delivered ticket, only a failed re-review of the armed head."""
    rows = (
        failed.select_related("ticket")
        .exclude(ticket__state__in=set(settled) - {_DELIVERED})
        .filter(~Q(ticket__state=_DELIVERED) | (_rearmed_failed_reviews() & ~_run_head_elsewhere()))
    )
    return [task for task in rows if task.ticket.state != _DELIVERED or _reviews_the_armed_head(task)]


def requeue_candidates(tasks: QuerySet[Task]) -> list[Task]:
    """The FAILED *tasks* the transient requeue still takes: unparked, unclaimed, on a live ticket."""
    failed = unparked(tasks.filter(status=Task.Status.FAILED)).without_kept_claims()
    return live_failed_tasks(failed, settled=Ticket.settled_states())


def _rearmed_failed_reviews() -> Q:
    """A failed review on a delivered ticket that ran after the latest re-arm, whose armed head nothing discharged."""
    after_rearm = TaskAttempt.objects.effective().filter(
        task=OuterRef("pk"), pk__gt=review_window_after("task__ticket__")
    )
    return (
        Q(ticket__state=_DELIVERED, status=Task.Status.FAILED, phase__in=phase_spellings(REVIEW_PHASE))
        & armed_head_undischarged("ticket__")
        & Q(Exists(after_rearm))
    )


def _run_head_elsewhere() -> Q:
    """SQL for a task whose pinned run head is not its ticket's ``reviewed_sha``: it judged another head."""
    run_head = Coalesce(
        Func(
            F("ticket__extra"),
            Value(REVIEW_RUN_HEAD_KEY),
            Cast("pk", TextField()),
            function="jsonb_extract_path_text",
            output_field=TextField(),
        ),
        Value(""),
        output_field=TextField(),
    )
    armed = reviewed_head_sql("ticket__")
    return ~Q(Exact(run_head, "")) & ~Q(Exact(run_head, armed))


def _reviews_the_armed_head(task: Task) -> bool:
    target = review_target_for_task(task)
    return target is not None and bool(armed := reviewed_head(task.ticket.extra)) and target.head_sha == armed


def _in_flight_review(ticket: Ticket) -> Task | None:
    return Task.objects.in_flight_for_phase(ticket.overlay, REVIEW_PHASE).filter(ticket=ticket).order_by("pk").first()


def _retire(ticket: Ticket, pr_state: str) -> bool:
    with transaction.atomic():
        if not can_proceed(ticket.ignore):
            logger.info(
                "Not retiring reviewer ticket %s: PR %s is %s but state %r has no ignore transition",
                ticket.pk,
                ticket.issue_url,
                pr_state,
                ticket.state,
            )
            return False
        ticket.ignore()
        ticket.save()
    logger.info("Retired reviewer ticket %s: PR %s is %s", ticket.pk, ticket.issue_url, pr_state)
    return True
