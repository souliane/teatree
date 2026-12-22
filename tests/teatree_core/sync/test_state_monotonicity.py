"""External trackers are advance-only signals — a sync never rewinds a ticket.

A PR-inferred state describes where an EXTERNAL system thinks a ticket sits, which
routinely lags the ticket's own FSM. Writing such a value unconditionally resets live
work: a shipped ticket with an open PR drops back to not-started and the loop's
scanners re-arm against delivered work.

The one ordering is ``Ticket.state_advances``; the class below pins it so a new
backend cannot reintroduce the asymmetry.
"""

from django.test import TestCase

from teatree.backends.gitlab.sync_prs import update_ticket
from teatree.core.models import Ticket
from teatree.core.sync import sync_followup  # noqa: F401 — pins this suite to the sync package


class TestSyncStateIsMonotonic(TestCase):
    """A lagging external signal never rewinds a ticket."""

    def test_gitlab_pr_inference_does_not_rewind_a_shipped_ticket(self) -> None:
        pr_url = "https://gitlab.com/org/repo/-/merge_requests/60"
        ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/org/repo/-/issues/60",
            state=Ticket.State.PR_OPENED,
            repos=["repo"],
        )

        update_ticket(
            ticket,
            {"title": "MR60"},
            pr_url,
            "repo",
            inferred_state=Ticket.State.NOT_STARTED,
        )

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED
        assert pr_url in ticket.extra["prs"]

    def test_state_advances_orders_the_lifecycle(self) -> None:
        assert Ticket.state_advances(Ticket.State.NOT_STARTED, Ticket.State.PR_OPENED)
        assert not Ticket.state_advances(Ticket.State.PR_OPENED, Ticket.State.NOT_STARTED)
        assert not Ticket.state_advances(Ticket.State.PR_OPENED, Ticket.State.PR_OPENED)
