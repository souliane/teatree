"""The moves of the first two started tickets, replayed from the recorded rows."""

import pytest
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.scorecard.moves import MoveKind, state_moves
from tests._scorecard_kit import at, move, ticket

S = Ticket.State
# (from, to, hour) for the first started ticket: 19 recorded rows, one hour apart.
_FIRST = [
    ("not_started", "scoped"),
    ("scoped", "work_started"),
    ("work_started", "plan_recorded"),
    ("plan_recorded", "coded"),
    ("coded", "tested"),
    ("tested", "work_started"),
    ("work_started", "plan_recorded"),
    ("plan_recorded", "coded"),
    ("coded", "tested"),
    ("tested", "work_started"),
    ("work_started", "plan_recorded"),
    ("plan_recorded", "coded"),
    ("coded", "tested"),
    ("tested", "coded"),
    ("coded", "work_started"),
    ("work_started", "plan_recorded"),
    ("plan_recorded", "coded"),
    ("coded", "tested"),
    ("tested", "coded"),
]
# 23 recorded rows of the second started ticket.
_SECOND = [
    ("not_started", "scoped"),
    ("scoped", "work_started"),
    ("work_started", "plan_recorded"),
    ("plan_recorded", "coded"),
    ("coded", "tested"),
    ("tested", "coded"),
    ("coded", "tested"),
    ("tested", "work_started"),
    ("work_started", "plan_recorded"),
    ("plan_recorded", "coded"),
    ("coded", "work_started"),
    ("work_started", "plan_recorded"),
    ("plan_recorded", "coded"),
    ("coded", "tested"),
    ("tested", "coded"),
    ("coded", "work_started"),
    ("work_started", "plan_recorded"),
    ("plan_recorded", "coded"),
    ("coded", "tested"),
    ("tested", "self_reviewed"),
    ("self_reviewed", "pr_opened"),
    ("pr_opened", "review_requested"),
    ("review_requested", "work_started"),
]


def _replay(number: int, rows: list[tuple[str, str]]) -> Ticket:
    row = ticket(number)
    for hour, (from_state, to_state) in enumerate(rows):
        move(row, from_state, to_state, at(hour))
    return row


def _numbers(row: Ticket, kind: MoveKind) -> list[int]:
    moves = state_moves(row.pk)
    return [index + 1 for index, each in enumerate(moves) if each.kind is kind]


@pytest.mark.django_db
class TestTheRecordedMovesOfTheFirstTwoStartedTickets(TestCase):
    def test_the_first_ticket_went_back_five_times_and_repeated_nine_forward_moves(self) -> None:
        row = _replay(654, _FIRST)

        assert len(state_moves(row.pk)) == 19
        assert _numbers(row, MoveKind.BACKWARD) == [6, 10, 14, 15, 19]
        assert _numbers(row, MoveKind.REPEATED) == [7, 8, 9, 11, 12, 13, 16, 17, 18]

    def test_the_second_ticket_went_back_six_times_and_repeated_nine_forward_moves(self) -> None:
        row = _replay(675, _SECOND)

        assert len(state_moves(row.pk)) == 23
        assert _numbers(row, MoveKind.BACKWARD) == [6, 8, 11, 15, 16, 23]
        assert _numbers(row, MoveKind.REPEATED) == [7, 9, 10, 12, 13, 14, 17, 18, 19]

    def test_a_row_whose_two_states_are_equal_records_no_move(self) -> None:
        row = _replay(900, [("not_started", "scoped"), ("scoped", "scoped"), ("scoped", "work_started")])

        assert [(m.from_state, m.to_state) for m in state_moves(row.pk)] == [
            ("not_started", "scoped"),
            ("scoped", "work_started"),
        ]
