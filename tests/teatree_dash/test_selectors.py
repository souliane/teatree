"""``build_kanban_columns`` groups tickets by FSM state with the right card badges."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.models.external_delivery import mark_external_delivery
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_external_review import record_settled_reviews
from teatree.core.models.transition import TicketTransition
from teatree.dash import selectors
from teatree.dash.selectors import STALE_ERROR_AFTER, BoardFilters, KanbanBoard, KanbanCard, build_kanban_columns
from tests.factories import PullRequestFactory, SessionFactory, TaskAttemptFactory, TaskFactory, TicketFactory

State = Ticket.State


def _cards_by_state(board: KanbanBoard) -> dict[str, list[KanbanCard]]:
    cards: dict[str, list[KanbanCard]] = {}
    for group in board.groups:
        for column in group.columns:
            cards[column.state] = list(column.cards)
    for column in board.hidden:
        cards[column.state] = list(column.cards)
    return cards


def _find_card(board: KanbanBoard, ticket_id: int) -> KanbanCard | None:
    for cards in _cards_by_state(board).values():
        for card in cards:
            if card.ticket_id == ticket_id:
                return card
    return None


def _column(board: KanbanBoard, state: str) -> selectors.KanbanColumn:
    return next(column for group in board.groups for column in group.columns if column.state == state)


class KanbanColumnPagingTestCase(TestCase):
    def test_a_column_shows_a_batch_of_ten_cards(self) -> None:
        for _ in range(15):
            TicketFactory(state=State.WORK_STARTED)

        column = _column(build_kanban_columns(), State.WORK_STARTED)

        assert (column.count, len(column.cards), column.page_size, column.has_next_page) == (15, 10, 10, True)

    def test_each_column_is_counted_in_the_database_and_builds_only_its_slice(self) -> None:
        for _ in range(25):
            TicketFactory(state=State.DELIVERED)
        TicketFactory(state=State.WORK_STARTED)

        with patch("teatree.dash.selectors._card", wraps=selectors._card) as build_card:
            board = build_kanban_columns(BoardFilters(pages={State.DELIVERED: 1}))

        delivered = _column(board, State.DELIVERED)
        assert (delivered.count, len(delivered.cards), delivered.page) == (25, 10, 1)
        assert _column(board, State.WORK_STARTED).count == 1
        assert build_card.call_count == 11

    def test_a_page_past_the_end_shows_the_last_page(self) -> None:
        for _ in range(15):
            TicketFactory(state=State.NOT_STARTED)

        column = _column(build_kanban_columns(BoardFilters(pages={State.NOT_STARTED: 99})), State.NOT_STARTED)

        assert (column.page, len(column.cards)) == (1, 5)

    def test_a_column_that_fits_one_page_is_not_split(self) -> None:
        for _ in range(10):
            TicketFactory(state=State.SCOPED)

        column = _column(build_kanban_columns(), State.SCOPED)

        assert (column.page, len(column.cards), column.count, column.has_next_page) == (0, 10, 10, False)


class BuildKanbanColumnsTestCase(TestCase):
    def test_tickets_land_in_their_state_column(self) -> None:
        started = TicketFactory(state=State.WORK_STARTED)
        merged = TicketFactory(state=State.MERGED)
        by_state = _cards_by_state(build_kanban_columns())
        assert [c.ticket_id for c in by_state[State.WORK_STARTED]] == [started.pk]
        assert [c.ticket_id for c in by_state[State.MERGED]] == [merged.pk]

    def test_card_carries_clickable_issue_link_for_forge_url(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED, issue_url="https://github.com/souliane/teatree/issues/3205")
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.issue_href == "https://github.com/souliane/teatree/issues/3205"
        assert card.issue_ref == "#3205"

    def test_card_has_no_link_for_synthetic_loop_key(self) -> None:
        ticket = TicketFactory(state=State.NOT_STARTED, issue_url="docs-refresh://t3-teatree/batch-1")
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.issue_href == ""
        assert card.issue_ref == ""

    def test_a_loop_anchor_row_is_no_card(self) -> None:
        anchor = TicketFactory(state=State.NOT_STARTED, issue_url="scanning-news://t3-teatree")
        assert _find_card(build_kanban_columns(), anchor.pk) is None

    def test_ignored_hidden_by_default_and_shown_on_toggle(self) -> None:
        ignored = TicketFactory(state=State.IGNORED)
        assert _find_card(build_kanban_columns(), ignored.pk) is None
        shown = build_kanban_columns(BoardFilters(include_ignored=True))
        assert _find_card(shown, ignored.pk) is not None

    def test_review_posted_hidden_by_default_and_shown_on_toggle(self) -> None:
        posted = TicketFactory(state=State.REVIEW_DELIVERED)
        assert _find_card(build_kanban_columns(), posted.pk) is None
        shown = build_kanban_columns(BoardFilters(include_ignored=True))
        assert _find_card(shown, posted.pk) is not None

    def test_settled_review_history_does_not_count_even_with_the_toggle(self) -> None:
        reviews = [
            TicketFactory(
                role=Ticket.Role.REVIEWER,
                state=State.REVIEW_DELIVERED,
                issue_url=f"https://gitlab.com/example/project/-/merge_requests/{number}",
            )
            for number in range(1, 4)
        ]
        record_settled_reviews(reviews[0].issue_url, "merged")
        record_settled_reviews(reviews[1].issue_url, "closed")

        board = build_kanban_columns(BoardFilters(include_ignored=True))

        column = next(column for column in board.hidden if column.state == State.REVIEW_DELIVERED)
        assert column.total_count == 1
        assert [card.ticket_id for card in column.cards] == [reviews[-1].pk]

    def test_active_dot_from_pending_task(self) -> None:
        ticket = TicketFactory(state=State.CODED)
        TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket), status="pending", phase="testing")
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.active is True
        assert card.active_phase == "testing"

    def test_active_dot_on_a_hand_delivered_ticket_with_no_task(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED)
        mark_external_delivery(ticket)
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert (card.active, card.active_phase) == (True, "")

    def test_no_active_dot_without_open_work(self) -> None:
        ticket = TicketFactory(state=State.DELIVERED)
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.active is False

    def test_last_error_from_task_attempt(self) -> None:
        ticket = TicketFactory(state=State.CODED)
        task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket))
        TaskAttemptFactory(task=task, error="boom: it failed")
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.last_error == "boom: it failed"

    def test_redispatch_hides_obsolete_cancellation_without_erasing_audit(self) -> None:
        ticket = TicketFactory(state=State.TESTED)
        old_task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket), phase="reviewing", status="failed")
        attempt = TaskAttemptFactory(task=old_task, error="cancelled: re-dispatched tomorrow")
        TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket), phase="reviewing", status="pending")

        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.last_error == ""
        assert TaskAttempt.objects.filter(pk=attempt.pk).exists()

    def test_new_task_does_not_hide_unrelated_failure(self) -> None:
        ticket = TicketFactory(state=State.TESTED)
        old_task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket), phase="reviewing", status="failed")
        TaskAttemptFactory(task=old_task, error="review found a defect")
        TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket), phase="reviewing", status="pending")

        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.last_error == "review found a defect"

    def test_last_error_cleared_when_latest_attempt_succeeded(self) -> None:
        # A later successful attempt (no error) must clear the red: the board
        # surfaces an error only when the MOST RECENT attempt carries one, so a
        # recovered/shipped ticket no longer renders stale red.
        ticket = TicketFactory(state=State.MERGED)
        task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket))
        TaskAttemptFactory(task=task, error="boom: it failed")
        TaskAttemptFactory(task=task, error="")
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.last_error == ""

    def test_last_error_expires_once_it_predates_the_freshness_window(self) -> None:
        # Cards rendered tracebacks naming paths that no longer exist
        # on this box. A failure old enough to predate the current deployment is not
        # current state, so the board stops presenting it as if it were.
        ticket = TicketFactory(state=State.CODED)
        task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket))
        attempt = TaskAttemptFactory(task=task, error='Traceback (most recent call last): File "/gone/tasks.py"')
        TaskAttempt.objects.filter(pk=attempt.pk).update(
            started_at=timezone.now() - STALE_ERROR_AFTER - timedelta(minutes=1)
        )
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.last_error == ""

    def test_a_fresh_error_still_renders(self) -> None:
        ticket = TicketFactory(state=State.CODED)
        task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket))
        attempt = TaskAttemptFactory(task=task, error="boom: it failed")
        TaskAttempt.objects.filter(pk=attempt.pk).update(
            started_at=timezone.now() - STALE_ERROR_AFTER + timedelta(minutes=1)
        )
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.last_error == "boom: it failed"

    def test_dwell_from_latest_transition(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED)
        TicketTransition.objects.create(
            ticket=ticket, from_state=State.SCOPED, to_state=State.WORK_STARTED, triggered_by="start"
        )
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.dwell != ""

    def test_pr_chips(self) -> None:
        ticket = TicketFactory(state=State.PR_OPENED)
        PullRequestFactory(ticket=ticket, repo="souliane/teatree", iid="42")
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert len(card.pr_chips) == 1
        assert card.pr_chips[0].iid == "42"

    def test_kind_filter(self) -> None:
        keep = TicketFactory(state=State.WORK_STARTED, kind="fix")
        TicketFactory(state=State.WORK_STARTED, kind="feature")
        board = build_kanban_columns(BoardFilters(kind="fix"))
        ids = [c.ticket_id for cards in _cards_by_state(board).values() for c in cards]
        assert ids == [keep.pk]

    def test_text_filter_matches_description(self) -> None:
        keep = TicketFactory(state=State.WORK_STARTED, short_description="fix the widget resizer")
        TicketFactory(state=State.WORK_STARTED, short_description="unrelated")
        board = build_kanban_columns(BoardFilters(text="widget"))
        ids = [c.ticket_id for cards in _cards_by_state(board).values() for c in cards]
        assert ids == [keep.pk]


class DwellMinutePrecisionTestCase(TestCase):
    def _dwell_after(self, elapsed: timedelta) -> str:
        baseline = timezone.now().replace(second=0, microsecond=0)
        ticket = TicketFactory(state=State.WORK_STARTED)
        transition = TicketTransition.objects.create(
            ticket=ticket, from_state=State.SCOPED, to_state=State.WORK_STARTED, triggered_by="start"
        )
        TicketTransition.objects.filter(pk=transition.pk).update(created_at=baseline)
        with patch("teatree.dash.selectors.timezone.now", return_value=baseline + elapsed):
            card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        return card.dwell

    def test_hour_dwell_format(self) -> None:
        assert self._dwell_after(timedelta(hours=1, minutes=5)) == "1 h 05 min"

    def test_day_dwell_format(self) -> None:
        assert self._dwell_after(timedelta(days=2, hours=3)) == "2 d 3 h"

    def test_cancelled_error_remains_visible_until_a_redispatch_exists(self) -> None:
        ticket = TicketFactory(state=State.TESTED)
        task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket), phase="reviewing", status="failed")
        TaskAttemptFactory(task=task, error="cancelled: before retry")
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.last_error == "cancelled: before retry"
        assert card.failure_retired is True

    def test_a_superseded_task_is_retired_but_a_stale_plan_stays_an_error(self) -> None:
        superseded = TicketFactory(state=State.CODED)
        TaskAttemptFactory(
            task=TaskFactory(ticket=superseded, session=SessionFactory(ticket=superseded), status="failed"),
            error="superseded: ticket reworked",
        )
        stale = TicketFactory(state=State.CODED)
        TaskAttemptFactory(
            task=TaskFactory(ticket=stale, session=SessionFactory(ticket=stale), status="failed"),
            error="plan_stale: the base moved under the plan",
        )
        board = build_kanban_columns()
        superseded_card = _find_card(board, superseded.pk)
        stale_card = _find_card(board, stale.pk)
        assert superseded_card is not None
        assert stale_card is not None
        assert (superseded_card.failure_kind, superseded_card.failure_retired) == ("superseded", True)
        assert (stale_card.failure_kind, stale_card.failure_retired) == ("plan_stale", False)

    def test_a_real_failure_is_not_marked_retired(self) -> None:
        ticket = TicketFactory(state=State.TESTED)
        task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket), phase="testing", status="failed")
        TaskAttemptFactory(task=task, error="Traceback (most recent call last): boom")
        card = _find_card(build_kanban_columns(), ticket.pk)
        assert card is not None
        assert card.last_error
        assert card.failure_retired is False

    def test_dwell_stays_constant_within_a_minute_and_never_shows_seconds(self) -> None:
        baseline = timezone.now().replace(second=0, microsecond=0)
        ticket = TicketFactory(state=State.WORK_STARTED)
        transition = TicketTransition.objects.create(
            ticket=ticket, from_state=State.SCOPED, to_state=State.WORK_STARTED, triggered_by="start"
        )
        TicketTransition.objects.filter(pk=transition.pk).update(created_at=baseline)
        with patch("teatree.dash.selectors.timezone.now", return_value=baseline + timedelta(seconds=5)):
            first = _find_card(build_kanban_columns(), ticket.pk)
        with patch("teatree.dash.selectors.timezone.now", return_value=baseline + timedelta(seconds=15)):
            second = _find_card(build_kanban_columns(), ticket.pk)
        with patch("teatree.dash.selectors.timezone.now", return_value=baseline + timedelta(seconds=65)):
            third = _find_card(build_kanban_columns(), ticket.pk)
        assert first is not None
        assert second is not None
        assert third is not None
        assert first.dwell == second.dwell == "< 1 min"
        assert third.dwell == "1 min"
