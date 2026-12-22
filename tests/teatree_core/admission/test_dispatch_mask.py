"""headless_admission_block_reason — the headless mirror of the claim gate.

``claim_admission_block_reason`` (``worker_quiescing`` + schema skew, covered by
``test_managers_quiescing.py``) cannot itself add a ``dispatch``-loop mask check —
``teatree.loops.enable_verdict`` transitively depends back on the leaf's own module
(``models`` -> ``managers`` -> ``managers_task_claim``), so the composition sits one
layer up instead. This is the coverage for that composition: it inherits every
``claim_admission_block_reason`` reason, then adds the mask of the loop that owns the work, and the
ticket-transition jobs' preamble that applies it.
"""

import datetime as dt
from unittest.mock import MagicMock, patch

import django.test
import pytest
from django.test import override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core import agent_runner, task_dispatch
from teatree.core.admission.dispatch_mask import OwningLoop, headless_admission_block_reason, ticket_transition
from teatree.core.admission.hold import AdmissionHold
from teatree.core.mode_resolution import clear_mode_override, set_mode_override
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import ConfigSetting, Loop, LoopState, Mode, Task, Ticket
from teatree.core.models.loop_preset import TOKEN_OUTAGE_PRESET
from teatree.core.runners.base import RunnerResult
from teatree.core.task_dispatch import admit_waiting_tasks, owner_message_hold
from teatree.core.tasks import execute_provision, execute_retrospect, execute_ship, execute_task, execute_teardown
from teatree.loop.slack_answer.coordinator_keeper import keep_the_coordinator
from teatree.loops.registry import iter_loops
from teatree.task_queues import tasks_setting
from tests.teatree_core.conftest import IMMEDIATE_BACKEND


class TestHeadlessAdmissionBlockReason(django.test.TestCase):
    def test_admitted_by_default(self) -> None:
        assert headless_admission_block_reason() == ""

    def test_worker_quiescing_still_blocks_it(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=True)

        assert headless_admission_block_reason() != ""

    def test_mode_override_masking_dispatch_off_blocks_it(self) -> None:
        Mode.objects.create(name="frozen-headless-test", entries={"dispatch": False, "dream": True})
        set_mode_override("frozen-headless-test", reason="test")

        reason = headless_admission_block_reason()

        assert reason != ""
        assert "dispatch" in reason

    def test_clearing_the_override_re_admits(self) -> None:
        Mode.objects.create(name="frozen-headless-test2", entries={"dispatch": False, "dream": True})
        set_mode_override("frozen-headless-test2", reason="test")
        assert headless_admission_block_reason() != ""

        clear_mode_override()

        assert headless_admission_block_reason() == ""

    def test_a_durable_hold_on_dispatch_blocks_it_with_no_mode_at_all(self) -> None:
        # The L4 emergency-pause layer, independent of any preset/override — the
        # `dispatch` loop can be held directly without a Mode ever being involved.
        LoopState.objects.pause("dispatch")

        assert headless_admission_block_reason() != ""

    def test_resuming_a_held_dispatch_loop_re_admits(self) -> None:
        LoopState.objects.pause("dispatch")
        assert headless_admission_block_reason() != ""

        LoopState.objects.resume("dispatch")

        assert headless_admission_block_reason() == ""


def widen_a_held_box(*loops: str) -> None:
    """Hold every loop, then admit *loops* one by one, as `t3 loop override <loop> on` does on a held box."""
    set_mode_override("off", reason="widened one loop at a time")
    Loop.objects.filter(name__in=loops).update(enabled=True)


class TestAdmittingOneLoopStartsNothingBeyondIt(django.test.TestCase):
    def setUp(self) -> None:
        widen_a_held_box("db_backup")
        self.enterContext(patch.object(task_dispatch, "execute_task"))
        self.runner = MagicMock()
        self.enterContext(patch.object(agent_runner, "get_agent_runner", return_value=self.runner))

    @staticmethod
    def seated(coordinator: int) -> bool:
        admit_waiting_tasks(at="test")
        return Task.objects.filter(pk=coordinator, admitted_at__isnull=False).exists()

    def test_the_coordinator_neither_takes_a_seat_nor_runs_until_its_loop_is_admitted(self) -> None:
        coordinator = keep_the_coordinator("")
        assert coordinator is not None

        assert not self.seated(coordinator.pk)
        assert "inbox" in execute_task.call(coordinator.pk, COORDINATING_PHASE)["skipped"]
        self.runner.assert_not_called()

        widen_a_held_box(OwningLoop.DISPATCH)
        assert not self.seated(coordinator.pk)

        widen_a_held_box(OwningLoop.COORDINATOR)
        assert self.seated(coordinator.pk)


class TestWithOnlyALocalLoopAdmitted(django.test.TestCase):
    def setUp(self) -> None:
        widen_a_held_box("db_backup")
        self.queue = execute_ship.get_backend()
        self.queue.clear()

    def test_no_ship_or_retrospect_body_runs_until_the_ship_loop_is_admitted(self) -> None:
        shipping = Ticket.objects.create(overlay="test", state=Ticket.State.PR_OPENED)
        delivering = Ticket.objects.create(overlay="test", state=Ticket.State.RETRO_RECORDED)
        stub = RunnerResult(ok=False, detail="stub")
        with (
            patch("teatree.core.runners.ShipExecutor") as ship,
            patch("teatree.core.runners.RetroPhaseMarker") as retro,
        ):
            ship.return_value.run.return_value = retro.return_value.run.return_value = stub
            assert execute_ship.call(shipping.pk)["skipped"]
            assert execute_retrospect.call(delivering.pk)["skipped"]
            ship.assert_not_called()
            retro.assert_not_called()

            widen_a_held_box("db_backup", "ship")
            execute_ship.call(shipping.pk)
            execute_retrospect.call(delivering.pk)

        ship.assert_called_once_with(shipping)
        retro.assert_called_once_with(delivering)

    def test_a_held_provision_asks_again_later_instead_of_being_lost(self) -> None:
        starting = Ticket.objects.create(
            overlay="test", state=Ticket.State.WORK_STARTED, repos=["repo-a"], extra={"branch": "1-x"}
        )
        with patch("teatree.core.runners.WorktreeProvisioner") as provisioner:
            execute_provision.call(starting.pk, 2)

        provisioner.assert_not_called()
        (again,) = self.queue.results
        assert (again.task.name, again.args) == ("execute_provision", [starting.pk, 2])
        assert again.task.run_after is not None


@override_settings(TASKS=tasks_setting())
class TestAHeldJobAsksAgainOnce(django.test.TestCase):
    def setUp(self) -> None:
        widen_a_held_box("db_backup")
        self.shipping = Ticket.objects.create(overlay="test", state=Ticket.State.PR_OPENED)

    def queued(self) -> list[DBTaskResult]:
        return list(
            DBTaskResult.objects.filter(task_path=execute_ship.module_path, args_kwargs__args__0=self.shipping.pk)
        )

    def test_at_the_owning_loops_cadence_and_never_twice(self) -> None:
        before = timezone.now()
        execute_ship.call(self.shipping.pk)
        execute_ship.call(self.shipping.pk)

        [again] = self.queued()
        cadence = Loop.objects.get(name=OwningLoop.SHIP).cadence_seconds
        assert again.run_after is not None
        assert again.run_after >= before + dt.timedelta(seconds=cadence)

    def test_not_once_the_ticket_has_left_the_state_it_waited_in(self) -> None:
        Ticket.objects.filter(pk=self.shipping.pk).update(state=Ticket.State.MERGED)

        assert execute_ship.call(self.shipping.pk) == {
            "ticket_id": self.shipping.pk,
            "skipped": True,
            "state": Ticket.State.MERGED,
        }
        assert self.queued() == []

    @override_settings(**IMMEDIATE_BACKEND)
    def test_a_backend_that_cannot_defer_is_recorded_not_dropped_silently(self) -> None:
        with self.assertLogs("teatree.core.admission.dispatch_mask", level="WARNING") as logged:
            held = execute_ship.call(self.shipping.pk)

        assert "cannot defer" in held["detail"]
        assert "cannot defer" in logged.output[0]


class TestTheTokenOutagePresetHoldsNoWorkThatNeedsNoModel(django.test.TestCase):
    def setUp(self) -> None:
        local = {"db_backup", "housekeeping", "resource_pressure", "snapshot_warmer"}
        entries = {name: name in local for name in Loop.objects.values_list("name", flat=True)}
        Mode.objects.update_or_create(name=TOKEN_OUTAGE_PRESET, defaults={"entries": entries})
        set_mode_override(TOKEN_OUTAGE_PRESET, reason="usage window parked")

    def test_the_owners_message_meets_the_model_guard_not_a_paused_loop(self) -> None:
        assert headless_admission_block_reason() != ""
        assert headless_admission_block_reason(owner_message=True) == ""
        assert owner_message_hold() is not AdmissionHold.PAUSED

    def test_a_push_and_its_pull_request_still_go_out(self) -> None:
        shipping = Ticket.objects.create(overlay="test", state=Ticket.State.PR_OPENED)
        with patch("teatree.core.runners.ShipExecutor") as ship:
            ship.return_value.run.return_value = RunnerResult(ok=False, detail="stub")
            execute_ship.call(shipping.pk)

        ship.assert_called_once_with(shipping)


class TestATransitionJobWhoseTicketIsGone(django.test.TestCase):
    def test_skips_and_says_why_instead_of_failing_with_a_traceback(self) -> None:
        gone = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
        gone_pk = gone.pk
        gone.delete()

        for job in (execute_provision, execute_ship, execute_retrospect, execute_teardown):
            with self.subTest(job.name):
                assert job.call(gone_pk) == {
                    "ticket_id": gone_pk,
                    "skipped": True,
                    "detail": "the ticket no longer exists",
                }


def test_a_held_transition_must_name_the_state_it_waits_in() -> None:
    with pytest.raises(TypeError, match="names the state it waits in"):
        ticket_transition(OwningLoop.SHIP, state="")


def test_every_owning_loop_is_a_registered_mini_loop() -> None:
    assert set(OwningLoop) <= {loop.name for loop in iter_loops()}
