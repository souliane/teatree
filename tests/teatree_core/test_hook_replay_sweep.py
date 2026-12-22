import pytest

from teatree.core.models import Task, Ticket
from teatree.core.question_heal import withdraw_healed
from tests.teatree_core.test_superseded_replay import _ticket, _wedge_over_a_task_that_predates_it


class TestHookReplaySweep:
    @pytest.mark.django_db
    def test_a_planning_wedge_heals_while_an_older_active_task_carries_the_plan(self) -> None:
        ticket = _ticket(413, Ticket.State.PLAN_RECORDED)
        row = _wedge_over_a_task_that_predates_it(ticket, Task.Status.PENDING)

        pending = withdraw_healed([row])

        row.refresh_from_db()
        assert pending == []
        assert row.dismissed_reason == f"ticket {ticket.pk} carries its plan's work in an active task"

    @pytest.mark.django_db
    def test_a_planning_wedge_stays_while_the_older_task_has_failed(self) -> None:
        ticket = _ticket(413, Ticket.State.PLAN_RECORDED)
        row = _wedge_over_a_task_that_predates_it(ticket, Task.Status.FAILED)

        assert withdraw_healed([row]) == [row]
