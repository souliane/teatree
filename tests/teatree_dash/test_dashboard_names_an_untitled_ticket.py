# test-path: cross-cutting — one ticket's name on every dashboard surface

from unittest.mock import patch

from django.urls import reverse

from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.dash.live import build_live_view
from teatree.dash.pr_board import build_pr_board
from teatree.dash.sessions import build_session_index
from teatree.dash.ticket_detail import build_ticket_detail
from tests.factories import PullRequestFactory, TaskFactory, TicketFactory
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_REQUEST = "https://gitlab.com/example-group/example-product/-/merge_requests/351"


class TestEveryDashboardSurfaceNamesAnUntitledTicketByItsRecordedRequest(TestCase):
    def test_the_board_drawer_live_sessions_and_pull_request_cards_show_the_request_title(self) -> None:
        ticket = TicketFactory(
            state=Ticket.State.WORK_STARTED,
            short_description="",
            extra={"prs": {_REQUEST: {"title": "Count the widgets (#12)"}}},
        )
        PullRequestFactory(ticket=ticket, url=_REQUEST, repo="example-group/example-product", iid=351)
        task = TaskFactory(ticket=ticket, phase="coding")
        task.claim(claimed_by="worker")
        TaskAttempt.objects.create(task=task, agent_session_id="sess-untitled", ended_at=None)

        with patch("teatree.dash.pr_board.read_inventory", return_value=()):
            pull_request_titles = [card.title for group in build_pr_board().groups for card in group.cards]
        detail = build_ticket_detail(ticket.pk)

        assert "Count the widgets" in self.client.get(reverse("dash:board_lifecycle")).content.decode()
        assert detail is not None
        assert detail.short_description == "Count the widgets"
        assert [row.short_description for row in build_live_view().running] == ["Count the widgets"]
        assert [row.short_description for row in build_session_index()] == ["Count the widgets"]
        assert pull_request_titles == ["Count the widgets"]
