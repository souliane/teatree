"""``Ticket.begin_planning`` — the ladder walk that makes a planning task consumable.

Scheduling planning is not enough on its own: ``Ticket.plan``'s FSM source is exclusively
WORK_STARTED and ``Task._apply_phase_transition``'s planning branch is guarded on the same
state, so a planning task minted on a NOT_STARTED ticket completes into nothing. These
tests pin the walk, its idempotence, and its refusals.
"""

import pytest
from django.test import TestCase

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.errors import InvalidTransitionError, TaskMintRefusedError
from teatree.core.models.transition import TicketTransition
from teatree.core.models.trivial_plan_skip import is_trivial_plan_skip, mark_trivial_plan_skip
from tests.factories import record_test_plan


def _author(state: str = Ticket.State.NOT_STARTED) -> Ticket:
    return Ticket.objects.create(role=Ticket.Role.AUTHOR, state=state, overlay="acme")


class TestTheLadderWalk(TestCase):
    def test_a_not_started_ticket_lands_started_with_a_planning_task(self) -> None:
        ticket = _author()

        task = ticket.begin_planning()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert task.phase == "planning"
        assert task.ticket_id == ticket.pk

    def test_a_scoped_ticket_converges_on_started(self) -> None:
        ticket = _author(Ticket.State.SCOPED)

        ticket.begin_planning()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED

    def test_an_already_started_ticket_stays_started(self) -> None:
        ticket = _author(Ticket.State.WORK_STARTED)

        ticket.begin_planning()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED

    def test_the_planning_completion_now_advances_the_ticket_to_coding(self) -> None:
        """The whole point of the walk: the ladder must actually continue past planning."""
        ticket = _author()
        task = ticket.begin_planning()
        record_test_plan(ticket, plan_text="the plan", recorded_by="t3:planner")

        task.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert Task.objects.filter(ticket=ticket, phase="coding").exists()


class TestIdempotenceAndRefusals(TestCase):
    def test_a_second_call_returns_the_in_flight_task(self) -> None:
        ticket = _author()
        first = ticket.begin_planning()

        assert ticket.begin_planning().pk == first.pk
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_a_ticket_past_the_early_states_is_refused(self) -> None:
        ticket = _author(Ticket.State.PLAN_RECORDED)

        with pytest.raises(InvalidTransitionError):
            ticket.begin_planning()

    def test_a_reviewer_ticket_is_refused_and_keeps_its_state(self) -> None:
        """The walk and the mint share one ``atomic``, so a refusal leaves no half-advanced row."""
        ticket = Ticket.objects.create(role=Ticket.Role.REVIEWER, state=Ticket.State.NOT_STARTED, overlay="acme")

        with pytest.raises(InvalidTransitionError):
            ticket.begin_planning()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_a_parent_task_is_threaded_onto_the_scheduled_task(self) -> None:
        parent_ticket = _author(Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=parent_ticket, agent_id="planning")
        parent = Task.objects.create(ticket=parent_ticket, session=session, phase="planning", subject="parent")
        ticket = _author()

        assert ticket.begin_planning(parent_task=parent).parent_task_id == parent.pk


class TestALoopsScheduleRowIsNeverWalked(TestCase):
    def _anchor(self) -> Ticket:
        return Ticket.objects.create(
            role=Ticket.Role.AUTHOR, overlay="t3-teatree", issue_url=LoopAnchorScheme.SCANNING_NEWS.url("t3-teatree")
        )

    def test_a_refused_planning_leaves_the_row_not_started_with_no_task_and_no_edge(self) -> None:
        anchor = self._anchor()

        with pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "):
            anchor.begin_planning()

        anchor.refresh_from_db()
        assert anchor.state == Ticket.State.NOT_STARTED
        assert not Task.objects.filter(ticket=anchor).exists()
        assert not TicketTransition.objects.filter(ticket=anchor).exists()

    def test_an_approved_start_on_the_row_begins_nothing(self) -> None:
        anchor = self._anchor()

        assert anchor.begin_planning_if_early_author() is None

        anchor.refresh_from_db()
        assert anchor.state == Ticket.State.NOT_STARTED
        assert not Task.objects.filter(ticket=anchor).exists()


class TestAStaleCandidateCannotClobberTheRow(TestCase):
    """The drain materialises its candidate list, so the instance reaching here is a snapshot.

    Both cases are invisible without a locked re-read: the row moved on, and the
    in-memory ``extra`` the full-row save would write back no longer describes it.
    """

    def test_a_concurrently_advanced_ticket_is_refused_not_walked_back(self) -> None:
        ticket = _author()
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.PLAN_RECORDED)

        with pytest.raises(InvalidTransitionError):
            ticket.begin_planning()

        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.PLAN_RECORDED

    def test_a_concurrently_written_extra_key_survives_the_walk(self) -> None:
        ticket = _author()
        mark_trivial_plan_skip(Ticket.objects.get(pk=ticket.pk), reason="one-line constant bump")

        ticket.begin_planning()

        assert is_trivial_plan_skip(Ticket.objects.get(pk=ticket.pk))
        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.WORK_STARTED
