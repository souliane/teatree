"""A colleague's review admitted at a merge request's head goes on there while its run does; anything else ends it."""

from collections.abc import Callable
from functools import partial

from teatree.config.phase_names import REVIEW_PHASES
from teatree.core.modelkit.review_origin import classed_as_own_request
from teatree.core.modelkit.review_state import ADMITTED_HEAD_KEY, reviewed_head
from teatree.core.models.newest_task import newest_review_run
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_review_admission import NO_REVIEW_PREFIXES, reviewer_tickets
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError, read_forge_head


def admitted_at(ticket: Ticket, live_head: Callable[[], str]) -> bool:
    """*ticket*'s review was admitted at the head *live_head* reads and still aims there, its newest run not dropped.

    Aiming elsewhere (a re-aim of its run, a verdict bound to another head) ends it while it lasts. The head is read
    last, so a ticket no admitted review aims at costs no forge read.
    """
    extra = ticket.extra or {}
    admitted = extra.get(ADMITTED_HEAD_KEY)
    if not admitted or reviewed_head(extra) != admitted:
        return False
    newest = newest_review_run(ticket)
    if newest is None:
        return False
    error = newest.attempts.effective().order_by("-pk").values_list("error", flat=True).first() or ""
    return not error.startswith(NO_REVIEW_PREFIXES) and live_head() == admitted


def continuing_colleague_review(slug: str, pr_id: int) -> bool:
    """A colleague's review whose run goes on at the head it was admitted at, which the forge still shows."""
    return any(
        _running(ticket) and admitted_at(ticket, partial(_live_head, ticket.issue_url))
        for ticket in reviewer_tickets(slug=slug, pr_id=pr_id)
        if not classed_as_own_request(ticket.extra)
    )


def _running(ticket: Ticket) -> bool:
    return ticket.tasks.filter(phase__in=REVIEW_PHASES, status__in=Task.Status.active()).exists()


def _live_head(url: str) -> str:
    try:
        return read_forge_head(url).head_sha
    except ForgeHeadUnreadableError:
        return ""


__all__ = ["admitted_at", "continuing_colleague_review"]
