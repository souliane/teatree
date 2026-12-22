# test-path: cross-cutting — drives the owner's Slack message through the cycle, the task model and the admission walk.
"""The owner's Slack message is admitted ahead of every other waiting task, even when the queue is full."""

from unittest.mock import Mock

import pytest
from django.core.management import call_command

from teatree.core import agent_admission as gate_mod
from teatree.core import task_dispatch as task_dispatch_mod
from teatree.core.admission import dispatch_mask, measured_runtime
from teatree.core.admission.measured_admission import Decision
from teatree.core.agent_admission import pending_lane_denial
from teatree.core.coordinator_turn import another_coordinator_waits
from teatree.core.managers_admission import COORDINATING_SEATS, NON_ADMIN_COORDINATING_SEATS
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import PendingChatInjection, Session, Task, Ticket
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.task_dispatch import admit_waiting_tasks, owner_message_hold
from teatree.loop.slack_answer.coordinator_route import start_coordinator_task
from teatree.loop.slack_answer.orchestration import WorkOrigin
from teatree.task_queues import COORDINATOR_TASK_QUEUE
from teatree.types import AskerLevel
from tests._expedite_kit import due_today
from tests._machine_probe import PINNED_ADMISSION_SEATS
from tests._owner_channel import OWNER_SLACK_ID, register_slack_person
from tests.teatree_core.conftest import HEALTHY_QUOTA_SIGNAL
from tests.teatree_loop.slack_answer.test_coordinator_route import RecordingBackend, _cycle, _say

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

#: Expedited tasks queued ahead of the owner's two messages.
_EXPEDITED_WAITING = 44


@pytest.fixture(autouse=True)
def runner(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(gate_mod, "read_quota_signal", lambda: HEALTHY_QUOTA_SIGNAL)
    job = Mock()
    monkeypatch.setattr(task_dispatch_mod, "execute_task", job)
    return job


def _task(ticket: Ticket, phase: str, status: str = Task.Status.PENDING) -> Task:
    return Task(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase, status=status)


def _expedited_waiting(count: int = _EXPEDITED_WAITING) -> list[Task]:
    # bulk_create skips the post_save walk: these rows only wait, as the live ones did.
    return Task.objects.bulk_create(
        [_task(Ticket.objects.create(extra=due_today()), "reviewing") for _ in range(count)]
    )


def _seats_taken(free: int = 0) -> None:
    from django.utils import timezone

    for _ in range(PINNED_ADMISSION_SEATS - free):
        ticket = Ticket.objects.create(extra=due_today())
        running = _task(ticket, "coding", Task.Status.CLAIMED)
        running.lease_expires_at = timezone.now() + timezone.timedelta(hours=1)
        running.save()


def _owners_message(ts: str = "100.0") -> Task:
    _say("are you the coordinator?", ts)
    _cycle(RecordingBackend())
    return Task.objects.filter(phase=COORDINATING_PHASE).latest("pk")


class TestTheOwnersMessageGoesFirst:
    def test_the_admission_walk_takes_it_before_every_expedited_task(self) -> None:
        _seats_taken(free=1)
        waiting = _expedited_waiting()
        coordinator = _owners_message()
        Task.objects.filter(pk=coordinator.pk).update(admitted_at=None)
        Task.objects.filter(pk__in=[task.pk for task in waiting]).update(admitted_at=None)

        enqueued = admit_waiting_tasks(at="test")

        assert enqueued[0] == coordinator.pk


def _admitted(task: Task) -> bool:
    task.refresh_from_db()
    return task.admitted_at is not None


class TestAFullQueueNeverHoldsIt:
    def test_every_seat_taken_and_44_expedited_tasks_waiting_it_is_admitted_on_its_own_executor(
        self, runner: Mock
    ) -> None:
        _seats_taken()
        waiting = _expedited_waiting()

        coordinator = _owners_message()

        assert _admitted(coordinator)
        runner.using.assert_any_call(queue_name=COORDINATOR_TASK_QUEUE)
        runner.using.return_value.enqueue.assert_any_call(coordinator.pk, COORDINATING_PHASE)
        assert not any(_admitted(task) for task in waiting)

    def test_a_second_message_waits_for_the_first_answer_not_for_the_queue(self) -> None:
        _seats_taken()
        _expedited_waiting()
        first = _owners_message()
        second = Task.objects.create(
            ticket=first.ticket, session=first.session, phase=COORDINATING_PHASE, slack_origin=first.slack_origin
        )

        assert not _admitted(second)

        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        admit_waiting_tasks(at="test")

        assert _admitted(second)

    def test_a_question_from_the_forge_gets_no_such_seat(self) -> None:
        _seats_taken()
        ticket = Ticket.objects.create()

        forge_question = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="answering"
        )

        assert not _admitted(forge_question)


def _host_in_peril(monkeypatch: pytest.MonkeyPatch) -> None:
    peril = Decision(PINNED_ADMISSION_SEATS, "peril: memory", PINNED_ADMISSION_SEATS, hold=True, inputs={})
    monkeypatch.setattr(gate_mod, "read_capacity", lambda _running: peril)
    monkeypatch.setattr(measured_runtime, "recorded_peril", lambda: "peril: memory")


class TestAnOverloadedHostStillSeatsIt:
    def test_a_host_in_peril_admits_it_and_holds_ordinary_work(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _host_in_peril(monkeypatch)
        ordinary = _task(Ticket.objects.create(), "coding")
        ordinary.save()

        coordinator = _owners_message()

        assert _admitted(coordinator)
        assert not _admitted(ordinary)

    def test_its_claim_is_not_refused_and_nothing_reports_it_held(self, monkeypatch: pytest.MonkeyPatch) -> None:
        coordinator = _owners_message()
        _host_in_peril(monkeypatch)

        assert pending_lane_denial(coordinator) is None
        assert owner_message_hold() is None


class TestTheDispatchMaskDoesNotHoldIt:
    def test_a_preset_that_masks_dispatch_still_admits_the_owners_message_and_nothing_else(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dispatch_mask, "loop_admits", lambda name: name == dispatch_mask.OwningLoop.COORDINATOR)
        ordinary = _task(Ticket.objects.create(), "coding")
        ordinary.save()

        coordinator = _owners_message()

        assert _admitted(coordinator)
        assert not _admitted(ordinary)

    def test_a_worker_that_is_quiescing_still_holds_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dispatch_mask, "claim_admission_block_reason", lambda: "this worker is quiescing")

        coordinator = _owners_message()

        assert not _admitted(coordinator)


class TestOnlyTheOwnersMessageStartsACoordinator:
    def test_the_generic_task_create_refuses_the_coordinating_phase(self) -> None:
        ticket = Ticket.objects.create(overlay="test")

        with pytest.raises(SystemExit):
            call_command("tasks", "create", ticket.pk, phase=COORDINATING_PHASE, reason="Answer me.")

        assert not Task.objects.filter(phase=COORDINATING_PHASE).exists()

    def test_a_child_of_a_coordinating_task_never_inherits_its_phase(self) -> None:
        coordinator = _owners_message()

        with pytest.raises(TaskMintRefusedError, match="refusing a coordinating task"):
            coordinator.spawn_child_tasks(["repo"])

        assert not coordinator.child_tasks.exists()


SECOND_ADMIN = "U_SECOND_ADMIN"
COLLEAGUE = "U_COLLEAGUE"


def _conversation(
    ts: str, *, sender: str = OWNER_SLACK_ID, channel: str = "D1", level: AskerLevel = AskerLevel.ADMIN
) -> Task:
    origin = WorkOrigin(
        overlay="",
        channel=channel,
        slack_ts=ts,
        coalesced_ts=(ts,),
        text=f"opened at {ts}",
        sender_id=sender,
        level=level,
    )
    return start_coordinator_task(origin, said=origin.text)


class TestTheSeatAndOverloadRulePerAskerLevel:
    def test_an_admins_conversation_is_seated_and_claimed_on_an_overloaded_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _host_in_peril(monkeypatch)

        admins = _conversation("100.0")

        assert _admitted(admins)
        assert pending_lane_denial(admins) is None

    @pytest.mark.parametrize("level", [AskerLevel.COLLEAGUE, AskerLevel.UNKNOWN])
    def test_another_askers_conversation_waits_on_an_overloaded_host(
        self, level: AskerLevel, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _host_in_peril(monkeypatch)

        theirs = _conversation("100.0", sender=COLLEAGUE, channel="D3", level=level)

        assert not _admitted(theirs)

    @pytest.mark.parametrize("level", [AskerLevel.COLLEAGUE, AskerLevel.UNKNOWN])
    def test_another_askers_seated_conversation_is_not_claimed_on_an_overloaded_host(
        self, level: AskerLevel, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        theirs = _conversation("100.0", sender=COLLEAGUE, channel="D3", level=level)
        assert _admitted(theirs)
        _host_in_peril(monkeypatch)

        assert pending_lane_denial(theirs) is not None

    def test_other_askers_hold_at_most_their_share_of_the_seats_and_an_admin_still_finds_one(self) -> None:
        seated = [
            _conversation(f"{100 + n}.0", sender=f"U_COLLEAGUE_{n}", channel=f"D_{n}", level=AskerLevel.COLLEAGUE)
            for n in range(NON_ADMIN_COORDINATING_SEATS)
        ]
        past_their_share = _conversation("800.0", sender="U_LATE", channel="D_LATE", level=AskerLevel.UNKNOWN)
        admins = _conversation("900.0")

        assert NON_ADMIN_COORDINATING_SEATS < COORDINATING_SEATS
        assert all(_admitted(task) for task in seated)
        assert not _admitted(past_their_share)
        assert _admitted(admins)


class TestTheAdminsShareOneSeat:
    def test_a_second_admins_message_waits_while_a_colleague_is_seated_beside_the_one_coordinator(self) -> None:
        first = _owners_message()
        register_slack_person(SECOND_ADMIN, superuser=True)
        register_slack_person(COLLEAGUE, superuser=False)
        _say("what is blocked?", "200.0", user=SECOND_ADMIN, channel="D2")
        _say("how are the started tickets going?", "300.0", user=COLLEAGUE, channel="D3")

        _cycle(RecordingBackend())

        seated = Task.objects.filter(phase=COORDINATING_PHASE, admitted_at__isnull=False)
        assert {task.slack_origin["channel"] for task in seated} == {"D1", "D3"}
        assert _admitted(first)
        assert PendingChatInjection.objects.get(slack_ts="200.0").loop_replied_at is None

    def test_a_second_admin_coordinating_task_waits_for_the_seat_and_continues_the_first_ones_conversation(
        self,
    ) -> None:
        first = _owners_message()

        second = _conversation("200.0", sender=SECOND_ADMIN, channel="D2")

        assert second.ticket_id == first.ticket_id
        assert second.parent_task_id == first.pk
        assert _admitted(first)
        assert not _admitted(second)
        assert another_coordinator_waits(first)

        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        admit_waiting_tasks(at="test")

        assert _admitted(second)

    def test_a_colleagues_waiting_task_never_makes_the_admins_session_yield(self) -> None:
        first = _owners_message()
        seated = [
            _conversation(f"{500 + n}.0", sender=f"U_C{n}", channel=f"D_C{n}", level=AskerLevel.COLLEAGUE)
            for n in range(NON_ADMIN_COORDINATING_SEATS)
        ]
        waiting = _conversation("600.0", sender="U_CW", channel="D_CW", level=AskerLevel.COLLEAGUE)

        assert not _admitted(waiting)
        assert not another_coordinator_waits(first)
        assert another_coordinator_waits(seated[0])


class TestACoordinatingTaskThatWaitsForTheSeatIsSeen:
    def test_the_task_that_holds_the_seat_does_not_wait_behind_itself(self) -> None:
        first = _owners_message()

        assert not another_coordinator_waits(first)

    def test_a_waiting_task_of_another_phase_is_not_counted(self) -> None:
        first = _owners_message()
        _seats_taken()
        _expedited_waiting(2)

        assert not another_coordinator_waits(first)
