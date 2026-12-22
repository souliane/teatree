"""What an admin's tap on a push card does: open the merge request, send the ticket back, or push without the checks."""

import logging

from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.modelkit.answer_text import option_label
from teatree.core.models import Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError
from teatree.started_tickets import ci_definition, handover, parks, phases, push_asks, push_job
from teatree.started_tickets.admin_answer import chosen_option

logger = logging.getLogger(__name__)


def _ticket_of(row: DeferredQuestion, prefix: str) -> Ticket | None:
    pk = row.dedupe_marker.removeprefix(prefix).partition(":")[0]
    return Ticket.objects.filter(pk=int(pk)).first() if pk.isdigit() else None


def _asked_branch(ticket: Ticket, row: DeferredQuestion) -> str:
    """The held branch whose content this card asked about; the card's marker names the branch and the content."""
    return next(
        (
            branch
            for branch, entry in ci_definition.held(ticket).items()
            if row.dedupe_marker.startswith(ci_definition.marker_of(ticket, branch, entry["digest"]))
        ),
        "",
    )


def _queue_pushes(ticket: Ticket, branches: list[str]) -> None:
    """Work whose push waited for the answer goes now, not after the next sweep."""
    rows = [Worktree.objects.filter(ticket=ticket, branch=branch).first() for branch in branches]
    requests = [
        push_job.Request(path=row.worktree_path, branch=row.branch, sha=sha)
        for row in rows
        if row is not None and (sha := local_tip(repo=row.worktree_path, ref=BranchRef(row.branch).qualified))
    ]
    if requests:
        push_job.queue(ticket.pk, requests)


def _send_back_to_work(ticket: Ticket, files: str) -> None:
    reason = f"An admin asked for a different approach to the CI definition change in {files}: leave it out."
    try:
        if ticket.state in phases.IN_REVIEW:
            ticket.reopen_on_plan()
            ticket.save()
        else:
            handover.carry(ticket, lambda: ticket.schedule_implementing("coding", reason=reason))
    except InvalidTransitionError:
        logger.warning("Ticket %s: it was not sent back to work after the answer; the sweep decides", ticket.pk)


def apply_ci_answer(row: DeferredQuestion) -> bool:
    """Approval opens the merge request and pushes what waited; another approach keeps it closed and reworks."""
    ticket = _ticket_of(row, ci_definition.CI_PREFIX)
    if ticket is None or not row.answered_by_an_admin:
        return False
    ticket.append_context(
        f"An admin answered the card about the CI definition change: {option_label(row.answer_text)}."
    )
    if not push_asks.answered(row, ci_definition.APPROVE):
        _send_back_to_work(ticket, ", ".join(ci_definition.changed_files(ticket)) or ci_definition.UNVERIFIED)
        return True
    if branch := _asked_branch(ticket, row):
        ci_definition.release(ticket, branch, stale_cards=False)
        _queue_pushes(ticket, [branch])
    if ticket.state == Ticket.State.SELF_REVIEWED and not ci_definition.held(ticket):
        try:
            phases.schedule(ticket, "shipping")
        except InvalidTransitionError:
            logger.warning("Ticket %s: shipping was not minted after the approval; the sweep decides", ticket.pk)
    return True


def apply_gates_answer(row: DeferredQuestion) -> bool:
    """Release the push and queue its retry with the checks unless an admin explicitly waived them."""
    ticket = _ticket_of(row, push_asks.GATES_PREFIX)
    if ticket is None or not row.answered_by_an_admin:
        return False
    waive = push_asks.waiver_answered(row)
    if not waive and ((chosen := chosen_option(row)) is None or chosen.label != push_asks.CHECK_AGAIN):
        return True
    asked_about = row.dedupe_marker.rpartition(":")[2]
    aborted = (ticket.extra or {}).get(push_asks.ABORTS_KEY) or {}
    heads = {branch: seen["sha"] for branch, seen in aborted.items() if seen["sha"].startswith(asked_about)}
    if waive:
        ticket.merge_extra(merge_into_dicts={push_asks.WAIVED_KEY: heads})
        parks.unpark(ticket, "an admin said to push without the checks")
    elif heads:
        ticket.merge_extra(pop_keys=[(push_asks.WAIVED_KEY, branch) for branch in heads])
        parks.unpark(ticket, "an admin chose to run the push checks again")
    _queue_pushes(ticket, list(heads))
    return True
