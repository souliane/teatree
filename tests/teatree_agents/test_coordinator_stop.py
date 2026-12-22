"""The owner's stop word halts the coordinator and everything it dispatched, and nothing else."""

import datetime as dt
from unittest.mock import Mock

from django.test import TestCase
from django.utils import timezone

from teatree.agents._runner_options import _build_options
from teatree.agents.coordinator_stop import halt_coordinators
from teatree.core.modelkit.dispatch_origin import DISPATCH_ORIGIN_ENV, dispatch_origin_tag
from teatree.core.models import Session, SessionCommand, Task, TaskAttempt, Ticket
from teatree.core.models.task_cancel_source import cancel_source, record_cancel
from teatree.core.models.thread_binding import ThreadBinding
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX
from teatree.loop.slack_answer.coordinator_conversation import (
    RETIRED_NOTE,
    UNSTARTED_RETIRED_AFTER,
    retire_unstarted_coordinators,
)


def _task(
    phase: str, *, status: str = Task.Status.PENDING, reason: str = "", overlay: str = "t3-teatree", channel: str = "C1"
) -> Task:
    ticket = Ticket.objects.create(overlay=overlay)
    ThreadBinding.bind(ticket=ticket, channel=channel, thread_ts=f"{ticket.pk}.0")
    session = Session.objects.create(ticket=ticket, overlay=overlay)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=status, execution_reason=reason)


class TestTheCoordinatorRunCarriesItsOrigin(TestCase):
    def test_the_shell_and_the_mcp_server_both_carry_the_task_id(self) -> None:
        task = _task("coordinating")

        options = _build_options(task, "ctx", phase="coordinating", skills=[])

        assert options.env[DISPATCH_ORIGIN_ENV] == str(task.pk)

    def test_another_phase_carries_no_origin(self) -> None:
        options = _build_options(_task("coding"), "ctx", phase="coding", skills=[])

        assert DISPATCH_ORIGIN_ENV not in options.env


def _open_command(task: Task) -> SessionCommand:
    return SessionCommand.objects.create(
        command_id=f"slack:task-{task.pk}",
        ticket=task.ticket,
        task=task,
        text="and the deploy?",
        outcome="accepted_new_turn",
    )


class TestHaltCoordinators(TestCase):
    def test_it_cancels_the_coordinator_and_what_it_dispatched(self) -> None:
        coordinator = _task("coordinating", status=Task.Status.CLAIMED)
        pending = _task("coding", reason=f"{dispatch_origin_tag(coordinator.pk)}Fix Y.")
        running = _task("testing", status=Task.Status.CLAIMED, reason=f"{dispatch_origin_tag(coordinator.pk)}Test Y.")

        halted = halt_coordinators("t3-teatree", "C1")

        assert halted == 3
        for task in (coordinator, pending, running):
            task.refresh_from_db()
            assert task.status == Task.Status.FAILED
            assert "the owner said stop" in task.failure_reason

    def test_it_leaves_work_the_coordinator_did_not_dispatch(self) -> None:
        _task("coordinating", status=Task.Status.CLAIMED)
        factory_work = _task("coding", reason="Fix Z.")
        someone_elses = _task("coding", reason=f"{dispatch_origin_tag(99999)}Fix W.")

        halt_coordinators("t3-teatree", "C1")

        for task in (factory_work, someone_elses):
            task.refresh_from_db()
            assert task.status == Task.Status.PENDING

    def test_it_leaves_another_overlays_coordinator_alone(self) -> None:
        other = _task("coordinating", status=Task.Status.CLAIMED, overlay="other-overlay")

        assert halt_coordinators("t3-teatree", "C1") == 0
        other.refresh_from_db()
        assert other.status == Task.Status.CLAIMED

    def test_it_leaves_another_channels_coordinator_alone(self) -> None:
        elsewhere = _task("coordinating", status=Task.Status.CLAIMED, channel="C2")
        here = _task("coordinating", status=Task.Status.CLAIMED, channel="C1")

        assert halt_coordinators("t3-teatree", "C1") == 1
        elsewhere.refresh_from_db()
        here.refresh_from_db()
        assert elsewhere.status == Task.Status.CLAIMED
        assert here.status == Task.Status.FAILED

    def test_it_ends_the_open_turns_of_the_coordinators_in_its_scope_whatever_became_of_their_runs(self) -> None:
        died_before = _task("coordinating", status=Task.Status.FAILED)
        other_overlay = _task("coordinating", status=Task.Status.CLAIMED, overlay="other-overlay")
        stopped, kept = _open_command(died_before), _open_command(other_overlay)

        halt_coordinators("t3-teatree", "C1")

        stopped.refresh_from_db()
        kept.refresh_from_db()
        assert stopped.turn_ended_at is not None
        assert kept.turn_ended_at is None

    def test_a_finished_dispatch_is_not_touched(self) -> None:
        coordinator = _task("coordinating", status=Task.Status.CLAIMED)
        done = _task("coding", status=Task.Status.COMPLETED, reason=f"{dispatch_origin_tag(coordinator.pk)}Done.")

        halt_coordinators("t3-teatree", "C1")

        done.refresh_from_db()
        assert done.status == Task.Status.COMPLETED

    def test_the_stop_ends_runs_and_leaves_every_ticket_where_it_was(self) -> None:
        coordinator = _task("coordinating", status=Task.Status.CLAIMED)
        dispatched = _task("coding", status=Task.Status.CLAIMED, reason=f"{dispatch_origin_tag(coordinator.pk)}Fix Y.")
        Ticket.objects.filter(pk=dispatched.ticket_id).update(state=Ticket.State.CODED)
        before = {ticket.pk: ticket.state for ticket in Ticket.objects.all()}

        assert halt_coordinators("t3-teatree", "C1") == 2

        assert {ticket.pk: ticket.state for ticket in Ticket.objects.all()} == before


class TestTheCancelRecordsWhoIssuedIt(TestCase):
    def test_the_owners_stop_word_is_recorded_as_the_owners_cancel(self) -> None:
        coordinator = _task("coordinating", status=Task.Status.CLAIMED)

        halt_coordinators("t3-teatree", "C1")

        assert cancel_source(coordinator) == "owner"

    def test_a_cancel_the_system_issues_is_recorded_as_the_systems(self) -> None:
        task = _task("coordinating")

        record_cancel(task, "superseded", source="system")

        assert cancel_source(task) == "system"

    def test_retiring_an_unstarted_coordinator_is_the_systems_cancel_not_the_owners(self) -> None:
        task, binding = _unstarted_past_the_hour()
        slack = _slack()

        assert retire_unstarted_coordinators(slack, binding.overlay, binding.channel, binding.thread_ts) == 1

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert cancel_source(task) == "system"
        assert "superseded" in task.failure_reason
        slack.post_reply.assert_called_once_with(channel=binding.channel, ts=binding.thread_ts, text=RETIRED_NOTE)

    def test_a_retired_coordinator_with_no_slack_origin_gets_no_line(self) -> None:
        task, binding = _unstarted_past_the_hour()
        Task.objects.filter(pk=task.pk).update(slack_origin={})
        slack = _slack()

        assert retire_unstarted_coordinators(slack, binding.overlay, binding.channel, binding.thread_ts) == 1
        slack.post_reply.assert_not_called()

    def test_an_attempt_admission_only_held_is_not_a_run_and_the_task_is_still_retired(self) -> None:
        task, binding = _unstarted_past_the_hour()
        TaskAttempt.objects.create(task=task, exit_code=0, error=f"{ADMISSION_HELD_PREFIX}no seat")

        assert retire_unstarted_coordinators(_slack(), binding.overlay, binding.channel, binding.thread_ts) == 1


class TestARetirementLeavesWhatAWorkerTouched(TestCase):
    def test_a_claimed_run_or_not_yet_due_coordinator_is_never_retired(self) -> None:
        touched = {
            "claimed": lambda task: Task.objects.filter(pk=task.pk).update(
                status=Task.Status.CLAIMED, claimed_at=timezone.now()
            ),
            "ran": lambda task: TaskAttempt.objects.create(task=task, exit_code=0),
            "not yet due": lambda task: Task.objects.filter(pk=task.pk).update(
                not_before=timezone.now() + dt.timedelta(hours=1)
            ),
        }
        for case, touch in touched.items():
            with self.subTest(case):
                task, binding = _unstarted_past_the_hour()
                touch(task)

                assert retire_unstarted_coordinators(_slack(), binding.overlay, binding.channel, binding.thread_ts) == 0
                task.refresh_from_db()
                assert task.status != Task.Status.FAILED


def _slack() -> Mock:
    return Mock(**{"post_reply.return_value": {"ok": True}})


def _unstarted_past_the_hour() -> tuple[Task, ThreadBinding]:
    task = _task("coordinating")
    binding = ThreadBinding.objects.get(ticket=task.ticket)
    Task.objects.filter(pk=task.pk).update(
        created_at=timezone.now() - UNSTARTED_RETIRED_AFTER - dt.timedelta(minutes=1),
        slack_origin={"channel": binding.channel, "slack_ts": binding.thread_ts},
    )
    return task, binding
