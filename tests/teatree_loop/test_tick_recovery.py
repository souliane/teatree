"""Boot/tick recovery step wiring — housekeeping sweeps run when due.

``_reap_stale_task_claims`` chains the boot sweeps, the transient auto-requeue,
and the stuck-ticket re-dispatch so a returned-failure task and a frozen ticket
both self-heal from the loop tick, never only from an explicit ``t3 recover``.
"""

import os
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.answering.escalation import ESCALATION_DEADLINE, UNSERVED_PREFIX, record_request
from teatree.core.models import DeferredQuestion, ModeOverride, Session, Task, TaskAttempt, Ticket
from teatree.core.models.plan_decision import PLAN_MISSING_PREFIX
from teatree.core.models.transition import TicketTransition
from teatree.core.tasks import drain_queue_body
from teatree.loop import mechanical_resources
from teatree.loop.dispatch import ActionPayload, DispatchAction
from teatree.loop.tick import TickReport
from teatree.loop.tick_budget import TICK_BUDGET_ENV, pass_spent
from teatree.loop.tick_recovery import _execute_mechanical, _reap_stale_task_claims
from teatree.paths import data_dir_root
from teatree.task_queues import tasks_setting
from tests._overlay_hooks import stub_overlay

_DB_TASKS = tasks_setting()


class TestReapStaleTaskClaims(TestCase):
    def setUp(self) -> None:
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        data_dir = patch.dict(os.environ, {"T3_DATA_DIR": temporary.name})
        data_dir.start()
        self.addCleanup(data_dir.stop)

    def test_a_request_past_its_escalation_deadline_is_settled_by_the_recovery_step(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/5685")
        asker = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="planning"),
            phase="planning",
            status=Task.Status.CLAIMED,
        )
        request = record_request(asker, kind="internal", message="Which migration order should I follow?")
        DeferredQuestion.objects.filter(pk=request.pk).update(
            created_at=timezone.now() - ESCALATION_DEADLINE - timedelta(minutes=1)
        )

        with patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps"):
            _reap_stale_task_claims()

        asker.refresh_from_db()
        assert asker.status == Task.Status.FAILED
        assert asker.failure_reason.startswith(UNSERVED_PREFIX)

    def test_an_answered_card_is_applied_by_the_recovery_step(self) -> None:
        card = DeferredQuestion.record("Start working on issue 1?", dedupe_marker="gate-start:1")
        card.apply_answer("skip", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        acted: list[int] = []

        def apply_start(row: DeferredQuestion) -> bool:
            acted.append(row.pk)
            return True

        overlay = stub_overlay(answer_appliers=lambda: {"gate-start:": apply_start})
        errors: dict[str, str] = {}

        with (
            patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps"),
            patch("teatree.core.overlay_loader.get_all_overlays", return_value={"gate": overlay}),
        ):
            _reap_stale_task_claims(errors)

        card.refresh_from_db()
        assert acted == [card.pk]
        assert card.applied_at is not None
        assert "recovery:apply_answered" not in errors

    def test_prelude_runs_once_inside_interval_and_refreshes_after_it(self) -> None:
        with (
            TemporaryDirectory() as root,
            patch.dict(os.environ, {"T3_DATA_DIR": root}),
            patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="stopped") as admission,
            patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps") as boot,
            patch("teatree.loop.question_drain.drain_pending_questions"),
        ):
            _reap_stale_task_claims()
            _reap_stale_task_claims()
            assert boot.call_count == 1
            assert admission.call_count == 1

            stamp = Path(root) / "recovery-prelude.stamp"
            stamp.write_text("0", encoding="utf-8")
            _reap_stale_task_claims()
            assert boot.call_count == 2
            assert admission.call_count == 2
            assert float(stamp.read_text(encoding="utf-8")) > 0

    def test_unwritable_stamp_runs_prelude_and_warns_with_path(self) -> None:
        with TemporaryDirectory() as root:
            blocked_parent = Path(root) / "file"
            blocked_parent.write_text("not a directory", encoding="utf-8")
            stamp = blocked_parent / "recovery-prelude.stamp"
            with (
                patch.dict(os.environ, {"T3_DATA_DIR": str(blocked_parent)}),
                patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="stopped"),
                patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps") as boot,
                patch("teatree.loop.question_drain.drain_pending_questions"),
                self.assertLogs("teatree.loop.tick_recovery", level="WARNING") as warnings,
            ):
                _reap_stale_task_claims()
            boot.assert_called_once()
            assert str(stamp) in "\n".join(warnings.output)

    def test_failed_prelude_retries_on_next_tick_inside_interval(self) -> None:
        with (
            TemporaryDirectory() as root,
            patch.dict(os.environ, {"T3_DATA_DIR": root}),
            patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="stopped"),
            patch(
                "teatree.core.worktree.recovery_sweeps.run_boot_sweeps",
                side_effect=[RuntimeError("unavailable"), None],
            ) as boot,
            patch("teatree.loop.question_drain.drain_pending_questions"),
        ):
            errors: dict[str, str] = {}
            _reap_stale_task_claims(errors)
            assert "recovery:boot_sweeps" in errors
            _reap_stale_task_claims({})
            assert boot.call_count == 2

    def test_a_stamp_from_the_future_does_not_silence_the_prelude(self) -> None:
        with TemporaryDirectory() as root:
            stamp = Path(root) / "recovery-prelude.stamp"
            stamp.write_text(str(time.time() + 3600), encoding="utf-8")
            with (
                patch.dict(os.environ, {"T3_DATA_DIR": root}),
                patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="stopped"),
                patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps") as boot,
                patch("teatree.loop.question_drain.drain_pending_questions"),
            ):
                _reap_stale_task_claims()
            boot.assert_called_once()
            assert float(stamp.read_text(encoding="utf-8")) < time.time() + 60

    def test_non_numeric_stamp_is_rewritten_so_the_throttle_recovers(self) -> None:
        with TemporaryDirectory() as root:
            stamp = Path(root) / "recovery-prelude.stamp"
            stamp.write_text("not-a-number", encoding="utf-8")
            with (
                patch.dict(os.environ, {"T3_DATA_DIR": root}),
                patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="stopped"),
                patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps") as boot,
                patch("teatree.loop.question_drain.drain_pending_questions"),
            ):
                _reap_stale_task_claims()
                _reap_stale_task_claims()
            boot.assert_called_once()
            assert float(stamp.read_text(encoding="utf-8")) > 0

    def test_unreadable_stamp_runs_prelude_and_warns_with_path(self) -> None:
        with TemporaryDirectory() as root:
            stamp = Path(root) / "recovery-prelude.stamp"
            stamp.write_bytes(b"\xff")
            with (
                patch.dict(os.environ, {"T3_DATA_DIR": root}),
                patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="stopped"),
                patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps") as boot,
                patch("teatree.loop.question_drain.drain_pending_questions"),
                self.assertLogs("teatree.loop.tick_recovery", level="WARNING") as warnings,
            ):
                _reap_stale_task_claims()
            boot.assert_called_once()
            assert str(stamp) in "\n".join(warnings.output)

    def test_unverified_stamp_runs_prelude_and_warns_with_path(self) -> None:
        with TemporaryDirectory() as root:
            stamp = Path(root) / "recovery-prelude.stamp"
            with (
                patch.dict(os.environ, {"T3_DATA_DIR": root}),
                patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="stopped"),
                patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps") as boot,
                patch("teatree.loop.question_drain.drain_pending_questions"),
                patch(
                    "teatree.loop.tick_recovery.os.fsync",
                    side_effect=lambda _descriptor: stamp.write_text("corrupt", encoding="utf-8"),
                ),
                self.assertLogs("teatree.loop.tick_recovery", level="WARNING") as warnings,
            ):
                _reap_stale_task_claims()
            boot.assert_called_once()
            assert str(stamp) in "\n".join(warnings.output)

    def test_shipping_hold_settle_is_skipped_when_claims_are_refused(self) -> None:
        with (
            patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="quiescing"),
            patch("teatree.loop.shipping_hold_settle.settle_held_tickets") as settle,
        ):
            _reap_stale_task_claims()
        settle.assert_not_called()

    def test_the_reviews_waiting_on_their_checks_are_read_even_when_claims_are_refused(self) -> None:
        with (
            patch("teatree.loop.tick_recovery._redispatch_block_reason", return_value="quiescing"),
            patch("teatree.agents.review_awaiting_checks.record_reviews_whose_checks_ended") as record,
        ):
            _reap_stale_task_claims()
        record.assert_called_once()

    def test_runs_the_transient_requeue_and_the_stuck_redispatch(self) -> None:
        transient = self._transient_failed_task()
        stuck = self._stuck_started_ticket()

        _reap_stale_task_claims()

        transient.refresh_from_db()
        assert transient.status == Task.Status.PENDING
        assert stuck.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 1

    def test_a_failing_boot_sweep_does_not_skip_the_other_two_and_is_recorded(self) -> None:
        # #5: the old shared suppress(RuntimeError) let the FIRST sweep's failure skip
        # BOTH later sweeps AND vanish. Each sweep must run independently, and a failure
        # must land in the errors sink (rendered in action_needed), never silently.
        transient = self._transient_failed_task()
        stuck = self._stuck_started_ticket()
        errors: dict[str, str] = {}

        with patch(
            "teatree.core.worktree.recovery_sweeps.run_boot_sweeps",
            side_effect=RuntimeError("boot sweep exploded"),
        ):
            _reap_stale_task_claims(errors)

        # The boot-sweep failure was recorded, not swallowed...
        assert "recovery:boot_sweeps" in errors
        assert "boot sweep exploded" in errors["recovery:boot_sweeps"]
        # ...and the other two sweeps still ran despite it.
        transient.refresh_from_db()
        assert transient.status == Task.Status.PENDING
        assert stuck.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 1

    def test_a_non_runtimeerror_sweep_failure_is_isolated_and_recorded(self) -> None:
        # A sweep can raise more than RuntimeError (a DatabaseError on a poison
        # row, a ValueError from a classifier). The old ``except RuntimeError`` let such
        # an exception abort the whole recovery step; the broadened ``except Exception``
        # must isolate it — record it in the errors sink AND still run the later sweeps.
        transient = self._transient_failed_task()
        stuck = self._stuck_started_ticket()
        errors: dict[str, str] = {}

        with patch(
            "teatree.core.worktree.recovery_sweeps.run_boot_sweeps",
            side_effect=ValueError("boot sweep hit a poison row"),
        ):
            _reap_stale_task_claims(errors)

        # The non-RuntimeError failure was recorded, not propagated...
        assert "recovery:boot_sweeps" in errors
        assert "ValueError" in errors["recovery:boot_sweeps"]
        # ...and the other two sweeps still ran despite it.
        transient.refresh_from_db()
        assert transient.status == Task.Status.PENDING
        assert stuck.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 1

    def test_a_stop_after_the_recovery_probe_re_dispatches_nothing_and_lifting_it_recovers_once(self) -> None:
        transient = self._transient_failed_task()
        stuck = self._stuck_started_ticket()
        unplanned = self._plan_refused_ticket()

        def the_fleet_stops_after_the_probe(_errors: object) -> str:
            ModeOverride.objects.set_override("off", reason="test: the owner stopped the fleet mid-recovery")
            return ""

        with patch("teatree.loop.tick_recovery._redispatch_block_reason", the_fleet_stops_after_the_probe):
            _reap_stale_task_claims()

        transient.refresh_from_db()
        unplanned.refresh_from_db()
        assert transient.status == Task.Status.FAILED
        assert not stuck.tasks.exists()
        assert unplanned.state == Ticket.State.NOT_STARTED
        assert not unplanned.tasks.filter(phase="planning").exists()

        ModeOverride.objects.all().delete()
        (data_dir_root() / "recovery-prelude.stamp").write_text("0", encoding="utf-8")
        _reap_stale_task_claims()
        _reap_stale_task_claims()

        transient.refresh_from_db()
        assert transient.status == Task.Status.PENDING
        assert stuck.tasks.filter(phase="planning").count() == 1
        assert unplanned.tasks.filter(phase="planning").count() == 1

    def _plan_refused_ticket(self) -> Ticket:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.NOT_STARTED, overlay="acme")
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
        )
        task.fail(
            reason=f"{PLAN_MISSING_PREFIX}refusing to dispatch t3:coder for ticket {ticket.pk} (coding)",
            by_holder=False,
        )
        return ticket

    def _transient_failed_task(self) -> Task:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.FAILED)
        TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now(),
            exit_code=1,
            error="outage_death: connection refused",
        )
        return task

    def _stuck_started_ticket(self) -> Ticket:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        transition = TicketTransition.objects.create(ticket=ticket, from_state="scoped", to_state="work_started")
        TicketTransition.objects.filter(pk=transition.pk).update(created_at=timezone.now() - timedelta(hours=48))
        return ticket

    def test_a_tick_with_no_budget_left_runs_no_recovery_step_and_retries_on_the_next_tick(self) -> None:
        transient = self._transient_failed_task()
        stuck = self._stuck_started_ticket()
        spent = patch.dict(os.environ, {TICK_BUDGET_ENV: f"{time.time() - 1:.3f}"})

        with spent:
            _reap_stale_task_claims()

        transient.refresh_from_db()
        assert transient.status == Task.Status.FAILED
        assert not stuck.tasks.exists()
        _reap_stale_task_claims()
        assert stuck.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 1

    def test_the_start_card_sweep_runs_before_a_step_that_spends_the_tick(self) -> None:
        def spend_the_tick() -> None:
            os.environ[TICK_BUDGET_ENV] = f"{time.time() - 1:.3f}"

        with (
            patch.dict(os.environ, {TICK_BUDGET_ENV: f"{time.time() + 600:.3f}"}),
            patch("teatree.core.worktree.recovery_sweeps.run_boot_sweeps", side_effect=spend_the_tick),
            patch("teatree.core.intake.ticket_start_approval.sweep") as start_cards,
        ):
            _reap_stale_task_claims()

        start_cards.assert_called_once_with(spent=pass_spent)

    def test_the_off_posture_redispatches_no_work(self) -> None:
        transient = self._transient_failed_task()
        stuck = self._stuck_started_ticket()
        ModeOverride.objects.set_override("off", reason="test: the operator stopped the fleet")

        _reap_stale_task_claims()

        transient.refresh_from_db()
        assert transient.status == Task.Status.FAILED
        assert not stuck.tasks.exists()


@override_settings(TASKS=_DB_TASKS)
class TestTheOffPostureAcrossTicks(TestCase):
    def test_ten_ticks_under_off_queue_nothing_then_lifting_re_admits_the_backlog(self) -> None:
        ModeOverride.objects.set_override("off", reason="test: the operator stopped the fleet")
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        queued = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        stuck = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        transition = TicketTransition.objects.create(ticket=stuck, from_state="scoped", to_state="work_started")
        TicketTransition.objects.filter(pk=transition.pk).update(created_at=timezone.now() - timedelta(hours=48))

        for _ in range(10):
            _reap_stale_task_claims()
            drain_queue_body()

        assert DBTaskResult.objects.count() == 0
        assert not TaskAttempt.objects.exists()
        assert list(Task.objects.values_list("pk", flat=True)) == [queued.pk]

        ModeOverride.objects.all().delete()

        assert drain_queue_body()["enqueued"] == [queued.pk]
        assert DBTaskResult.objects.count() == 1


class TestAnUnreadableAdmissionVerdictHoldsReDispatch(TestCase):
    def test_re_dispatch_waits_and_the_read_failure_is_recorded(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        transient = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding", status=Task.Status.FAILED
        )
        TaskAttempt.objects.create(task=transient, ended_at=timezone.now(), exit_code=1, error="outage_death: refused")
        errors: dict[str, str] = {}

        with patch("teatree.core.managers.claim_admission_block_reason", side_effect=RuntimeError("settings locked")):
            _reap_stale_task_claims(errors)

        transient.refresh_from_db()
        assert transient.status == Task.Status.FAILED
        assert errors == {"recovery:admission": "RuntimeError: settings locked"}


_BOOM = RuntimeError("boom")

#: zone -> (payload, the dependency that fails). Each handler once wrapped its whole body in
#: ``except Exception``, so the failure below never reached ``report.errors``.
_FAILING_HANDLERS: dict[str, tuple[dict[str, object], Callable[[], AbstractContextManager[object]]]] = {
    "run_db_backup": (
        {},
        lambda: patch("django.tasks.Task.enqueue", side_effect=_BOOM),
    ),
    "refresh_snapshot": (
        {"config": object()},
        lambda: patch("teatree.utils.django_db.snapshot_warmer.refresh_reference_snapshot", side_effect=_BOOM),
    ),
    "report_ratchet_staleness": (
        {"stale": [["ratchet", "path", "ref"]], "repo": "core"},
        lambda: patch("teatree.loop.mechanical_ratchet_staleness.notify_user", side_effect=_BOOM),
    ),
    "free_resources": (
        {"resource": "disk"},
        lambda: patch.object(mechanical_resources, "_plan_disk", side_effect=_BOOM),
    ),
    "sweep_artifacts": ({}, lambda: patch("teatree.core.models.ResourcePressureMarker.load", side_effect=_BOOM)),
    "close_dead_issue": (
        {"url": "https://github.com/o/r/issues/9", "reason": "dead"},
        lambda: patch("teatree.core.overlay_loader.get_overlay", side_effect=_BOOM),
    ),
}


class TestAFailingMechanicalHandlerReachesTheTick(TestCase):
    """A handler that failed must not read as a handler that did its job.

    ``_execute_mechanical`` isolates every handler and records a raise in ``report.errors`` —
    the statusline's ``scanner errors`` line and the ``WARN`` lines ``t3 loops tick`` prints.
    """

    def test_the_failure_is_recorded_and_the_next_action_still_runs(self) -> None:
        for zone, (payload, failing) in sorted(_FAILING_HANDLERS.items()):
            with self.subTest(zone=zone):
                ran: list[str] = []
                report = TickReport(started_at=datetime.now(UTC))
                report.actions = [
                    DispatchAction(kind="mechanical", zone=zone, detail="x", payload=cast("ActionPayload", payload)),
                    DispatchAction(kind="mechanical", zone="sentinel", detail="x", payload={}),
                ]
                sentinel = {"sentinel": lambda _p, ran=ran: ran.append("sentinel")}

                with failing(), patch.dict("teatree.loop.mechanical.HANDLERS", sentinel):
                    _execute_mechanical(report)

                assert report.errors == {f"{zone}[?]": "RuntimeError: boom"}
                assert ran == ["sentinel"]
