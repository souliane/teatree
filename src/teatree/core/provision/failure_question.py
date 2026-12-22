"""The question a failed intake provision raises, and the proof that its trigger has healed.

A ticket that names no repository checks nothing out and raises no question: its agent names
them (:mod:`teatree.core.intake.ticket_repos`). ``execute_provision`` retries a failure the runner marks
retryable on :data:`PROVISION_RETRY_DELAYS` before asking. A question that was asked is withdrawn
once :func:`provision_failures_healed` proves every repo on its ticket has a live checkout.
"""

import datetime as dt
import re
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.config import OverlayEntry
from teatree.core.models import Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.worktree.worktree_roots import CheckoutState, probe_checkout

if TYPE_CHECKING:
    from django.tasks import Task as DjangoTask

PROVISION_FAILURE_MARKER_RE = re.compile(r"provision-failure:([0-9]+)")

WORK_IN_FLIGHT = "work_in_flight"

#: Stays well inside the 24h stale-READY expiry of the job queue.
PROVISION_RETRY_DELAYS: tuple[dt.timedelta, ...] = tuple(
    dt.timedelta(minutes=minutes) for minutes in (2, 5, 15, 30, 60, 120)
)

NO_REPOSITORY_NAMED_YET = "no repository is named for the ticket yet; its planning step names them"

CHECKOUT_RETRY = "`ticket_add_repos` with the same repositories queues the checkout again and adds nothing twice"


def provision_failure_marker(ticket_pk: int) -> str:
    return f"provision-failure:{ticket_pk}"


def provision_retry_delay(attempt: int) -> dt.timedelta | None:
    """The wait before retry ``attempt + 1``, or ``None`` once the budget is spent."""
    if 0 <= attempt < len(PROVISION_RETRY_DELAYS):
        return PROVISION_RETRY_DELAYS[attempt]
    return None


def requeue_provision(job: "DjangoTask", ticket_id: int, attempt: int) -> bool:
    """Queue *job* again as retry ``attempt`` + 1; ``False`` once the budget is spent or the backend cannot defer."""
    delay = provision_retry_delay(attempt)
    if delay is None or not job.get_backend().supports_defer:
        return False
    job.using(run_after=timezone.now() + delay).enqueue(ticket_id, attempt + 1)
    return True


def record_provision_failure_question(
    ticket: Ticket, detail: str, *, retry: str = "", work_in_flight: bool = False
) -> DeferredQuestion:
    """Surface a ticket whose named repositories did not provision as one durable, deduped ``DeferredQuestion``.

    *retry* names the seam that re-runs the checkout; without it the question names ``workspace ticket``, which
    marks the ticket as delivered by hand. With *work_in_flight* the ticket's work already runs, so no state it
    reaches answers the question: only a live checkout of every repo, or the ticket finishing, does.
    """
    where = ticket.issue_url or f"ticket {ticket.pk}"
    overlay = ticket.overlay or "<overlay>"
    # `workspace ticket` is the idempotent seam that reaches checkout CREATION; `worktree provision` only resolves one.
    reprovision = OverlayEntry.t3_command(ticket.overlay, "workspace ticket")
    retry = retry or (
        f"`{reprovision} {ticket.issue_url}`"
        if ticket.issue_url
        else f"`{reprovision}` re-run against this ticket's issue reference"
    )
    if PlanArtifact.objects.filter(ticket=ticket).exists():
        hold = "Its plan is recorded, but its work has no checkout of this repo until it provisions."
    elif work_in_flight:
        hold = "Its work already runs, but it has no checkout of this repo until it provisions."
    else:
        hold = "Every repo must provision before planning starts, so the ticket holds at STARTED until this one does."
    question = (
        f"Provision failed on {where} (overlay {overlay}): {detail}. {hold} Retry checkout creation "
        f"from the venue that owns the worktrees ({retry})?"
    )
    return DeferredQuestion.record(
        question,
        dedupe_marker=provision_failure_marker(int(ticket.pk)),
        evidence={WORK_IN_FLIGHT: True} if work_in_flight else None,
    )


def _hold_lifted_by(state: str, *, work_in_flight: bool) -> bool:
    return state in Ticket.finished_states() if work_in_flight else state not in Ticket.EARLY_STATES


def provision_failures_healed(questions: Sequence[DeferredQuestion]) -> dict[int, str]:
    """Question pk -> reason, for each provision-failure row whose ticket is past the hold or has every repo live.

    The hold exists only while the ticket sits in ``Ticket.EARLY_STATES``; a ticket beyond them heals
    its row whether or not a ``Worktree`` row exists, except a row raised for work in flight, which only a
    finished ticket heals. Positive-only: a missing ticket, an early ticket with no repos, or any repo
    short of a checkout ``probe_checkout`` proves live keeps the row. A recorded path alone is a claim —
    the provisioner keeps a reused row's stale path when re-provisioning fails.
    """
    tickets = {
        question.pk: int(match.group(1))
        for question in questions
        if (match := PROVISION_FAILURE_MARKER_RE.fullmatch(question.dedupe_marker))
    }
    if not tickets:
        return {}
    ticket_rows = list(Ticket.objects.filter(pk__in=set(tickets.values())).values_list("pk", "repos", "state"))
    repos = {pk: ticket_repos for pk, ticket_repos, _ in ticket_rows}
    states = {pk: state for pk, _, state in ticket_rows}
    in_flight = {
        question.pk: bool(question.evidence.get(WORK_IN_FLIGHT)) for question in questions if question.pk in tickets
    }
    live: dict[int, set[str]] = defaultdict(set)
    for worktree in Worktree.objects.filter(ticket_id__in=repos):
        path = worktree.worktree_path
        if path and probe_checkout(Path(path)) is CheckoutState.CHECKOUT:
            live[worktree.ticket_id].add(worktree.repo_path)
    return {
        question_pk: f"ticket {ticket_pk} has moved on to {state}, so the provisioning hold no longer applies"
        for question_pk, ticket_pk in tickets.items()
        if (state := states.get(ticket_pk)) and _hold_lifted_by(state, work_in_flight=in_flight[question_pk])
    } | {
        question_pk: f"ticket {ticket_pk} now has a live checkout for every repo ({', '.join(wanted)})"
        for question_pk, ticket_pk in tickets.items()
        if (wanted := list(repos.get(ticket_pk) or [])) and set(wanted) <= live[ticket_pk]
    }
