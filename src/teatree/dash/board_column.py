"""The column a ticket is drawn in: its FSM state, raised to what the forge already shows.

A merge request recorded as open (by the ship path or by manual reconciliation) means the work
is in review whatever state the ticket's FSM has reached, so an author ticket behind it is drawn
under "PR opened" and its card names the FSM state it is really in. Merged rows need no such
lift: the per-tick reconcile moves those tickets itself.
"""

from django.db.models import Case, CharField, Exists, F, OuterRef, QuerySet, Value, When
from django.utils import timezone

from teatree.core.forge_read import FORGE_READ_KEY, FORGE_READ_STALE_AFTER, forge_read_is_stale
from teatree.core.modelkit.due_date import due_now_annotation
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.replay_cursor import ReplayCursor
from teatree.core.models.ticket import Ticket
from teatree.dash.issue_link import issue_link
from teatree.request_cache import cached_per_request
from teatree.utils.url_slug import pr_ref_from_url

State = Ticket.State

BEFORE_PR_STATES: tuple[str, ...] = (
    State.NOT_STARTED,
    State.SCOPED,
    State.WORK_STARTED,
    State.PLAN_RECORDED,
    State.CODED,
    State.TESTED,
    State.SELF_REVIEWED,
)
LIVE_PR_STATES: tuple[str, ...] = (
    PullRequest.State.OPEN,
    PullRequest.State.REVIEW_REQUESTED,
    PullRequest.State.APPROVED,
)
#: The states the board janitor still reads the forge for, so a missing read matters there.
FORGE_FOLLOWED_STATES: tuple[str, ...] = (*BEFORE_PR_STATES, State.PR_OPENED, State.REVIEW_REQUESTED)


def with_board_column(tickets: QuerySet[Ticket]) -> QuerySet[Ticket]:
    """Annotate ``board_column``, ``has_live_pr`` and whether it is expedited on *tickets*, in the same query."""
    live_pr = Exists(PullRequest.objects.filter(ticket_id=OuterRef("pk"), state__in=LIVE_PR_STATES))
    return tickets.annotate(
        **due_now_annotation(),
        has_live_pr=live_pr,
        board_column=Case(
            When(live_pr, role=Ticket.Role.AUTHOR, state__in=BEFORE_PR_STATES, then=Value(State.PR_OPENED)),
            default=F("state"),
            output_field=CharField(),
        ),
    )


def board_column(ticket: Ticket) -> str:
    return str(getattr(ticket, "board_column", ticket.state))


@cached_per_request
def _recently_replayed() -> frozenset[str]:
    return ReplayCursor.objects.projects_read_since(timezone.now() - FORGE_READ_STALE_AFTER)


def forge_unread(ticket: Ticket, requests: list[PullRequest]) -> bool:
    """Whether the board shows this ticket's column without a recent definite answer from its source.

    A recorded open merge request decides the column, so only the replay of its project counts.
    """
    if ticket.state not in FORGE_FOLLOWED_STATES:
        return False
    if getattr(ticket, "has_live_pr", False):
        replayed = _recently_replayed()
        return any(
            ReplayCursor.project_key(ref.host_kind, ref.slug) not in replayed
            for pr in requests
            if pr.state in LIVE_PR_STATES and (ref := pr_ref_from_url(pr.url)) is not None
        )
    return bool(issue_link(ticket.issue_url)[0]) and forge_read_is_stale(ticket.extra, key=FORGE_READ_KEY)
