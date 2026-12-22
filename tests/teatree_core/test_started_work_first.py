"""The production admission walk seats a started ticket's task before a ticket that has not started."""

import datetime as dt
from unittest.mock import patch

from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from teatree.core import agent_admission as gate_mod
from teatree.core import task_dispatch as task_dispatch_mod
from teatree.core.admission.measured_admission import Decision
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.signals import _auto_enqueue_task
from teatree.core.task_dispatch import admit_waiting_tasks
from tests._expedite_kit import due_today
from tests._machine_probe import pinned_capacity_inputs
from tests.factories import record_test_plan
from tests.teatree_core.conftest import HEALTHY_QUOTA_SIGNAL

_NEXT_PHASE = {"planning": "coding", "coding": "testing"}
#: Three measured seats hold one back for expedited work, so two ordinary tasks are seated.
_SEATS = 3


def _ticket(name: str, state: str = Ticket.State.WORK_STARTED, **fields: object) -> Ticket:
    return Ticket.objects.create(issue_url=f"https://x/{name}", state=state, **fields)


def _waiting(ticket: Ticket, phase: str, *, parent: Task | None = None, age: dt.timedelta | None = None) -> Task:
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase, parent_task=parent
    )
    if age is not None:
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - age)
    return task


def _new_ticket(name: str) -> Task:
    return _waiting(_ticket(name), "planning", age=dt.timedelta(hours=30))


class _WalkCase(TestCase):
    seats = 8

    def setUp(self) -> None:
        capacity = Decision(self.seats, "headroom", self.seats, hold=False, inputs=pinned_capacity_inputs())
        for name, signal in (("read_quota_signal", HEALTHY_QUOTA_SIGNAL), ("read_capacity", capacity)):
            self.enterContext(patch.object(gate_mod, name, return_value=signal))
        self.enterContext(patch.object(task_dispatch_mod, "execute_task"))
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")


class TestTheFourTaskExample(_WalkCase):
    seats = _SEATS

    def test_the_last_ordinary_seat_goes_to_the_started_coding_not_the_day_old_new_ticket(self) -> None:
        colleague = _waiting(_ticket("colleague", role=Ticket.Role.REVIEWER), "reviewing")
        coding = _waiting(_ticket("coding", Ticket.State.PLAN_RECORDED), "coding", age=dt.timedelta(minutes=40))
        mr_ticket = _ticket("self-review", Ticket.State.SELF_REVIEWED)
        PullRequest.objects.record_opened(ticket=mr_ticket, url="https://github.com/example-org/example-repo/pull/1")
        self_review = _waiting(mr_ticket, "reviewing")
        new = _new_ticket("new")

        assert admit_waiting_tasks(at="test") == [colleague.pk, self_review.pk, coding.pk]
        new.refresh_from_db()
        assert new.admitted_at is None


class TestTheWalkSeatsStartedWorkFirst(_WalkCase):
    def test_a_ticket_whose_only_planning_attempt_failed_still_waits_behind_started_work(self) -> None:
        retry = _new_ticket("retry")
        Task.objects.create(ticket=retry.ticket, session=retry.session, phase="planning", status=Task.Status.FAILED)
        replanned = _ticket("replanned")
        record_test_plan(replanned)
        replan = _waiting(replanned, "planning")

        assert admit_waiting_tasks(at="test") == [replan.pk, retry.pk]

    def test_an_open_merge_request_makes_the_ticket_started(self) -> None:
        new = _new_ticket("new")
        ticket = _ticket("with-mr")
        PullRequest.objects.record_opened(ticket=ticket, url="https://github.com/example-org/example-repo/pull/2")
        planning = _waiting(ticket, "planning")

        assert admit_waiting_tasks(at="test") == [planning.pk, new.pk]

    def test_control_an_expedited_new_ticket_still_goes_before_started_work(self) -> None:
        coding = _waiting(_ticket("started", Ticket.State.PLAN_RECORDED), "coding")
        expedited = _waiting(_ticket("expedited", extra=due_today()), "planning")

        assert admit_waiting_tasks(at="test") == [expedited.pk, coding.pk]

    def test_control_a_nit_follow_up_stays_behind_a_new_ticket_once_started(self) -> None:
        nit = _waiting(_ticket("nit", Ticket.State.PLAN_RECORDED, extra={"nit_follow_up": True}), "coding")
        new = _new_ticket("new")

        assert admit_waiting_tasks(at="test") == [new.pk, nit.pk]

    def test_control_an_aged_maintenance_task_keeps_its_place_ahead_of_started_coding(self) -> None:
        coding = _waiting(_ticket("started", Ticket.State.PLAN_RECORDED), "coding")
        maintenance = _waiting(_ticket("maintenance"), "escalation_composing", age=dt.timedelta(hours=13))

        assert admit_waiting_tasks(at="test") == [maintenance.pk, coding.pk]


class TestThreeStartedAndFourNewTicketsOverTwoSeats(_WalkCase):
    seats = 3

    def _replay(self) -> tuple[list[Task], int]:
        """Serve the backlog round by round; return the seats in order and those a new ticket took past started work."""
        new = {_new_ticket(f"new-{index}").ticket_id for index in range(4)}
        for name in ("a", "b", "c"):
            _waiting(_ticket(f"started-{name}", Ticket.State.PLAN_RECORDED), "coding")
        served: list[Task] = []
        jumped = 0
        while seated := list(Task.objects.filter(pk__in=admit_waiting_tasks(at="replay")).order_by("admitted_at")):
            for task in seated:
                started_waiting = Task.objects.filter(status=Task.Status.PENDING, admitted_at__isnull=True).exclude(
                    ticket_id__in=new
                )
                jumped += task.ticket_id in new and started_waiting.exists()
            for task in seated:
                Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
                if task.phase == "planning":
                    Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.PLAN_RECORDED)
                    new.discard(task.ticket_id)
                if (phase := _NEXT_PHASE.get(task.phase)) is not None:
                    _waiting(task.ticket, phase, parent=task)
            served.extend(seated)
        return served, jumped

    def test_no_new_ticket_takes_a_seat_while_started_work_waits(self) -> None:
        served, jumped = self._replay()

        assert len(served) == 3 * 2 + 4 * 3
        assert jumped == 0
        last_started = max(index for index, task in enumerate(served) if "started-" in task.ticket.issue_url)
        assert last_started == 6
