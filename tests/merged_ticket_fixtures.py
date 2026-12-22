"""A merged ticket with no admission stamp, so its merge card reads "not measured"."""

from datetime import timedelta

from django.utils import timezone

from teatree.core.models.pull_request import PullRequest
from teatree.core.models.ticket import Ticket
from teatree.core.models.transition import TicketTransition
from tests.factories import PullRequestFactory, TicketFactory, TicketTransitionFactory


def pull_request_url(number: int) -> str:
    return f"https://example.test/pull/{number}"


def merged_ticket(number: int, *, merged_ago: timedelta) -> Ticket:
    ticket = TicketFactory(state=Ticket.State.MERGED, issue_url=f"https://example.test/issues/{number}")
    PullRequestFactory(ticket=ticket, url=pull_request_url(number), iid=str(number), state=PullRequest.State.MERGED)
    merge = TicketTransitionFactory(ticket=ticket, from_state=Ticket.State.PR_OPENED, to_state=Ticket.State.MERGED)
    TicketTransition.objects.filter(pk=merge.pk).update(created_at=timezone.now() - merged_ago)
    return ticket
