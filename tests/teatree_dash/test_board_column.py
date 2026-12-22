"""The board draws a ticket where the forge already shows it, and says when the forge was not re-read."""

from datetime import timedelta

from django.template.loader import render_to_string
from django.test import TestCase
from django.utils import timezone

from teatree.core.forge_read import FORGE_READ_KEY
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.replay_cursor import ReplayCursor
from teatree.core.models.ticket import Ticket
from teatree.dash.selectors import KanbanBoard, KanbanCard, build_kanban_columns
from teatree.dash.ticket_detail import build_ticket_detail
from tests.factories import PullRequestFactory, TicketFactory

State = Ticket.State
_ISSUE = "https://gitlab.com/example-group/example-repo/-/work_items/{}"
_MR = "https://gitlab.com/team/project/-/merge_requests/{}"


def _placed(board: KanbanBoard, ticket_id: int) -> tuple[str, KanbanCard]:
    placed = [
        (column.state, card)
        for group in board.groups
        for column in group.columns
        for card in column.cards
        if card.ticket_id == ticket_id
    ]
    assert len(placed) == 1, placed
    return placed[0]


class BoardColumnFollowsTheForgeTestCase(TestCase):
    def test_an_author_ticket_with_an_open_merge_request_is_drawn_under_pr_opened(self) -> None:
        ticket = TicketFactory(state=State.NOT_STARTED, role=Ticket.Role.AUTHOR)
        PullRequestFactory(ticket=ticket, state=PullRequest.State.OPEN)

        column, card = _placed(build_kanban_columns(), ticket.pk)

        assert column == State.PR_OPENED
        assert card.fsm_state_label == "Not started"

    def test_a_code_reviewed_ticket_is_shown_as_code_reviewed_everywhere_on_the_dashboard(self) -> None:
        ticket = TicketFactory(state=State.SELF_REVIEWED, role=Ticket.Role.AUTHOR)
        PullRequestFactory(ticket=ticket, state=PullRequest.State.OPEN)

        board = build_kanban_columns()
        headings = {column.state: column.label for group in board.groups for column in group.columns}
        _column, card = _placed(board, ticket.pk)

        assert headings[State.SELF_REVIEWED] == "Code-reviewed"
        assert card.fsm_state_label == "Code-reviewed"
        assert build_ticket_detail(ticket.pk).state_label == "Code-reviewed"

    def test_the_lifted_column_counts_the_ticket(self) -> None:
        ticket = TicketFactory(state=State.CODED, role=Ticket.Role.AUTHOR)
        PullRequestFactory(ticket=ticket, state=PullRequest.State.REVIEW_REQUESTED)

        board = build_kanban_columns()
        counts = {column.state: column.count for group in board.groups for column in group.columns}

        assert (counts[State.CODED], counts[State.PR_OPENED]) == (0, 1)

    def test_a_closed_or_merged_merge_request_does_not_lift_the_card(self) -> None:
        closed = TicketFactory(state=State.CODED, role=Ticket.Role.AUTHOR)
        PullRequestFactory(ticket=closed, state=PullRequest.State.CLOSED)

        column, card = _placed(build_kanban_columns(), closed.pk)

        assert (column, card.fsm_state_label) == (State.CODED, "")

    def test_a_reviewer_ticket_keeps_its_own_column(self) -> None:
        ticket = TicketFactory(state=State.NOT_STARTED, role=Ticket.Role.REVIEWER)
        PullRequestFactory(ticket=ticket, state=PullRequest.State.OPEN)

        column, _ = _placed(build_kanban_columns(), ticket.pk)

        assert column == State.NOT_STARTED


class ForgeNotReReadMarkerTestCase(TestCase):
    def _card(self, *, extra: dict[str, str], issue_url: str) -> KanbanCard:
        ticket = TicketFactory(state=State.WORK_STARTED, issue_url=issue_url, extra=extra)
        return _placed(build_kanban_columns(), ticket.pk)[1]

    def test_a_forge_ticket_never_read_is_marked(self) -> None:
        assert self._card(extra={}, issue_url=_ISSUE.format(1)).forge_unread is True

    def test_a_recent_definite_read_clears_the_marker(self) -> None:
        fresh = {FORGE_READ_KEY: timezone.now().isoformat()}

        assert self._card(extra=fresh, issue_url=_ISSUE.format(2)).forge_unread is False

    def test_a_read_older_than_two_hours_is_marked_again(self) -> None:
        old = {FORGE_READ_KEY: (timezone.now() - timedelta(hours=3)).isoformat()}

        assert self._card(extra=old, issue_url=_ISSUE.format(3)).forge_unread is True

    def test_a_ticket_with_nothing_on_the_forge_is_never_marked(self) -> None:
        assert self._card(extra={}, issue_url="").forge_unread is False

    def test_a_fresh_issue_answer_does_not_hide_an_unread_merge_request_that_decides_the_column(self) -> None:
        fresh = timezone.now().isoformat()
        ticket = TicketFactory(state=State.CODED, issue_url=_ISSUE.format(5), extra={FORGE_READ_KEY: fresh})
        PullRequestFactory(ticket=ticket, state=PullRequest.State.OPEN)

        column, card = _placed(build_kanban_columns(), ticket.pk)

        assert (column, card.forge_unread) == (State.PR_OPENED, True)

    def test_a_recent_replay_of_the_merge_request_project_clears_the_marker_on_a_lifted_card(self) -> None:
        ticket = TicketFactory(state=State.CODED, issue_url=_ISSUE.format(6))
        PullRequestFactory(ticket=ticket, state=PullRequest.State.OPEN, url=_MR.format(6))
        ReplayCursor.objects.advance(project="team/project", family="merge_request", to=timezone.now())

        assert _placed(build_kanban_columns(), ticket.pk)[1].forge_unread is False

    def test_a_replay_older_than_two_hours_or_none_marks_the_lifted_card(self) -> None:
        ticket = TicketFactory(state=State.CODED, issue_url=_ISSUE.format(7))
        PullRequestFactory(ticket=ticket, state=PullRequest.State.OPEN, url=_MR.format(7))
        assert _placed(build_kanban_columns(), ticket.pk)[1].forge_unread is True

        ReplayCursor.objects.advance(
            project="team/project", family="merge_request", to=timezone.now() - timedelta(hours=3)
        )

        assert _placed(build_kanban_columns(), ticket.pk)[1].forge_unread is True

    def test_a_merge_request_on_a_forge_nothing_replays_is_always_marked(self) -> None:
        ticket = TicketFactory(state=State.CODED, issue_url=_ISSUE.format(8))
        PullRequestFactory(ticket=ticket, state=PullRequest.State.OPEN)

        assert _placed(build_kanban_columns(), ticket.pk)[1].forge_unread is True

    def test_the_card_renders_the_marker(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED, issue_url=_ISSUE.format(4))
        card = _placed(build_kanban_columns(), ticket.pk)[1]
        html = render_to_string("dash/components/ticket.html", {"variant": "card", "card": card})

        assert "May be out of date" in html
