"""A lost lease does not overrule the phase's own completion evidence.

The case is a shipping task that pushed its branch, opened the pull request and its
ticket advanced to ``review_requested`` with the PR attached — then the row was recorded
``failed`` / ``lease_lost`` because the heartbeat's renewal lost the claim generation. The
work landed; only the bookkeeping said otherwise, and that false failure is exactly what
the auto-repair sweep reads as "re-do this".

These pin the split: a lease loss WITH landing evidence records the outcome the evidence
supports; a lease loss WITHOUT it parks the run to resume, with the instructions it was given,
and never writes over a row another claim holds.
"""

import asyncio
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch

from django.db import OperationalError, connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.agent_sandbox.dispatch_settlement import fail_dispatch
from teatree.agents import runner_interruption
from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.agents.live_control import ControlOutcome, ControlReceipt, LiveFence
from teatree.agents.live_framing import MAX_INPUT_BYTES
from teatree.agents.live_idle import IdlePolicy
from teatree.agents.live_registry import shared_registry
from teatree.agents.operator_pause_notice import operator_pause_reason
from teatree.agents.prompt import build_task_prompt
from teatree.agents.runner import HarnessOutcome, _outcome_failure
from teatree.agents.runner_heartbeat import HeartbeatRuntime, drive_with_heartbeat
from teatree.agents.runner_watchdog import LoopWatchdog
from teatree.agents.usage_window import record_park
from teatree.agents.usage_window_signal import ParkOptions
from teatree.core.claim_liveness import RELEASED_CLAIM
from teatree.core.modelkit.task_failure_taxonomy import (
    LEASE_LOSS_PARKS,
    FailureKind,
    RecoveryStrategy,
    recovery_strategy,
)
from teatree.core.models import PullRequest, SeatLostError, Session, SessionCommand, Task, TaskAttempt, Ticket
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.task_claim import claim
from teatree.core.models.task_operator_pause import release_operator_pause
from teatree.core.sandbox_slot_wait import requeue_unseated
from teatree.core.worktree.checkout_fence import park_task_checkout
from teatree.utils.thread_db import close_thread_db_connections
from tests.teatree_agents._sdk_fake import (
    CompactingTestSession,
    InterruptibleSession,
    OneSessionHarness,
    SteerableTestSession,
)

_REVIEWED_HEAD = "a1b2c3d4" * 5
_ROW_COMPLETED = "lease lost for task 1: the row is already completed — the attempt has nothing left to hand over"


def _lease_lost(
    *, reason: str = "lease lost for task 1: re-claimed by a competing worker", agent_text: str = ""
) -> HarnessOutcome:
    return HarnessOutcome(agent_text=agent_text, result_message=None, stuck_reason=reason, lease_lost=True)


def _watchdog_breach() -> HarnessOutcome:
    return HarnessOutcome(agent_text="", result_message=None, stuck_reason="turns ceiling exceeded: 500 > 200")


def _reclaim(task: Task) -> None:
    Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    assert Task.objects.filter(pk=task.pk).reclaim_orphaned_claims() == 1


class _Dispatch(TestCase):
    def _task(self, *, phase: str = "shipping", state: str = Ticket.State.REVIEW_REQUESTED) -> Task:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=state)
        return self._claimed_task(ticket, phase=phase)

    def _reviewing_task(self, *, reviewed_sha: str = _REVIEWED_HEAD) -> Task:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            issue_url="https://github.com/o/r/pull/7",
            extra={"reviewed_sha": reviewed_sha},
        )
        return self._claimed_task(ticket, phase="reviewing")

    def _claimed_task(self, ticket: Ticket, *, phase: str) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        return Task.objects.create(
            ticket=ticket,
            session=session,
            phase=phase,
            status=Task.Status.CLAIMED,
            claimed_by="worker-A",
            claimed_at=timezone.now(),
        )


class TestLandedWorkIsNotRecordedFailed(_Dispatch):
    def test_a_shipping_task_that_opened_its_pr_is_not_failed(self) -> None:
        task = self._task()

        attempt = _outcome_failure(task, _lease_lost(), phase="shipping")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.exit_code == 0
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert task.failure_kind != FailureKind.LEASE_LOST

    def test_the_recorded_attempt_carries_the_evidence_and_the_lease_loss(self) -> None:
        task = self._task()

        attempt = _outcome_failure(task, _lease_lost(), phase="shipping")

        assert attempt is not None
        summary = str(attempt.result["summary"])
        assert "review_requested" in summary
        assert "lease" in summary

    def test_an_unowned_row_lands_completed_so_nothing_re_dispatches_it(self) -> None:
        # The in-process reclaim requeued the row PENDING and nobody took it up; leaving
        # it there re-dispatches work that already shipped.
        task = self._task()
        _reclaim(task)

        _outcome_failure(task, _lease_lost(), phase="shipping")

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_a_live_successors_claim_is_never_stolen(self) -> None:
        # A genuinely competing worker holds the row now. Recording OUR evidence must not
        # terminate the claim it is working under.
        task = self._task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED, claimed_by="worker-B")

        _outcome_failure(task, _lease_lost(), phase="shipping")

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "worker-B"

    def test_a_late_exit_records_current_landing_evidence_without_finishing_its_successor(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.REVIEW_REQUESTED)
        Task.objects.filter(pk=task.pk).update(claimed_by="worker-B", claimed_at=timezone.now())
        attempt = _outcome_failure(task, _lease_lost(), phase=task.phase)
        assert attempt is not None
        assert "review_requested" in str(attempt.result["summary"])
        task.refresh_from_db()
        assert (task.status, task.claimed_by) == (Task.Status.CLAIMED, "worker-B")

    def test_an_open_pull_request_is_evidence_even_when_the_state_lagged(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        PullRequest.objects.create(
            ticket=task.ticket,
            url="https://github.com/o/r/pull/7",
            repo="o/r",
            iid="7",
            state=PullRequest.State.OPEN,
        )

        attempt = _outcome_failure(task, _lease_lost(), phase="shipping")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.exit_code == 0
        assert task.status != Task.Status.FAILED


class TestACompletedRowIsNeverRecordedFailed(_Dispatch):
    """The row completed; the heartbeat noticed afterwards — that is a no-op, not a failure.

    The case: the task reached COMPLETED, the still-running
    heartbeat's next renewal found the claim generation gone and the run was interrupted, and the
    interruption was written over a finished row as ``failed`` / ``lease_lost``.
    """

    def test_the_completed_row_survives_the_interruption(self) -> None:
        task = self._reviewing_task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED, claimed_by="")

        attempt = _outcome_failure(task, _lease_lost(reason=_ROW_COMPLETED), phase="reviewing")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.exit_code == 0
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert task.failure_kind != FailureKind.LEASE_LOST

    def test_the_recorded_attempt_still_names_the_interruption(self) -> None:
        task = self._reviewing_task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED, claimed_by="")

        attempt = _outcome_failure(task, _lease_lost(reason=_ROW_COMPLETED), phase="reviewing")

        assert attempt is not None
        assert _ROW_COMPLETED in str(attempt.result["summary"])


class TestAReviewThatRecordedItsVerdictIsNotFailed(_Dispatch):
    """A recorded verdict at the reviewed head IS the reviewing phase's landed output."""

    def _verdict(self, task: Task) -> None:
        ReviewVerdict.record(
            pr_id=7,
            slug="o/r",
            reviewed_sha=_REVIEWED_HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer",
            ticket=task.ticket,
        )

    def test_a_requeued_review_with_a_verdict_lands_completed(self) -> None:
        # The in-process reclaim requeued the row PENDING; leaving it there re-dispatches a
        # review that already produced its verdict for this head.
        task = self._reviewing_task()
        self._verdict(task)
        _reclaim(task)

        attempt = _outcome_failure(task, _lease_lost(), phase="reviewing")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.exit_code == 0
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert _REVIEWED_HEAD[:8] in str(attempt.result["summary"])

    def test_a_requeued_review_that_recorded_nothing_parks_to_resume(self) -> None:
        task = self._reviewing_task()
        _reclaim(task)

        attempt = _outcome_failure(task, _lease_lost(), phase="reviewing")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.error.startswith("checkpoint_parked: lease lost")
        assert task.status == Task.Status.PENDING
        assert task.failure_kind == ""

    def test_a_requeued_review_without_a_verdict_stays_pending(self) -> None:
        task = self._reviewing_task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, claimed_by="")

        attempt = _outcome_failure(task, _lease_lost(), phase="reviewing")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.exit_code == 0
        assert "the row was left alone" in attempt.result["summary"]
        assert task.status == Task.Status.PENDING
        assert not task.failure_kind


class TestALeaseLossWithoutEvidenceParks(_Dispatch):
    def test_a_shipping_task_that_landed_nothing_parks_to_resume(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        interrupted = _lease_lost(agent_text="Prepared the release notes.")

        attempt = _outcome_failure(task, interrupted, phase="shipping")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.error.startswith("checkpoint_parked: lease lost")
        assert "Prepared the release notes." in attempt.result.get("summary", "")
        assert task.status == Task.Status.PENDING
        assert task.claimed_by == ""
        assert task.not_before is not None
        assert task.not_before <= timezone.now()
        assert task.failure_kind == ""

    def test_a_new_owners_claim_is_never_overwritten(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        Task.objects.filter(pk=task.pk).update(claimed_by="worker-B", claimed_at=timezone.now())

        attempt = _outcome_failure(task, _lease_lost(), phase="shipping")

        row = Task.objects.get(pk=task.pk)
        assert row.status == Task.Status.CLAIMED
        assert row.claimed_by == "worker-B"
        assert row.failure_kind == ""
        assert attempt is not None
        assert attempt.exit_code == 0
        assert "lease lost" in str(attempt.result["summary"])

    def test_a_run_whose_lease_loss_parks_are_spent_fails_for_a_person(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now(),
            exit_code=1,
            error=f"checkpoint_parked: lease lost for task {task.pk}: re-claimed by a competing worker",
            park_repeats=LEASE_LOSS_PARKS - 1,
        )

        attempt = _outcome_failure(task, _lease_lost(), phase="shipping")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.error.startswith("stuck_loop: lease lost")
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.LEASE_LOST
        assert recovery_strategy(task.failure_kind) is RecoveryStrategy.HALT

    def test_a_successors_due_checkpoint_is_kept(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, **RELEASED_CLAIM)
        successor = Task.objects.get(pk=task.pk)
        successor.claim(claimed_by="worker-B")
        checkpoint = replace(_watchdog_breach(), checkpointed=True, stuck_reason="deploy checkpoint")
        parked = _outcome_failure(successor, checkpoint, phase=task.phase)

        _outcome_failure(task, _lease_lost(), phase=task.phase)

        assert task.attempts.effective().order_by("-pk").first() == parked

    def test_a_late_provider_park_cannot_end_a_successors_claim(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, **RELEASED_CLAIM)
        successor = Task.objects.get(pk=task.pk)
        successor.claim(claimed_by="worker-B")

        attempt = record_park(task, reason="limit_parked: upstream limit", not_before=timezone.now())

        successor.refresh_from_db()
        assert successor.status == Task.Status.CLAIMED
        assert attempt.error == "limit_parked: upstream limit"
        assert not task.attempts.effective().exists()

    def test_an_expired_runner_cannot_settle_a_successors_checkout_or_sandbox_dispatch(self) -> None:
        for route in ("checkout", "sandbox slot", "sandbox dispatch"):
            with self.subTest(route=route):
                task = self._task(state=Ticket.State.SELF_REVIEWED)
                _reclaim(task)
                successor = Task.objects.get(pk=task.pk)
                successor.claim(claimed_by="worker-B")

                if route == "checkout":
                    park_task_checkout(task, reason="checkout busy")
                elif route == "sandbox slot":
                    requeue_unseated(task, SeatLostError("seat disappeared"))
                else:
                    fail_dispatch(task, "sandbox dispatch refused")

                successor.refresh_from_db()
                assert successor.status == Task.Status.CLAIMED
                assert not task.attempts.effective().exists()
                assert task.attempts.count() == 1

    def test_a_watchdog_failure_cannot_end_a_successors_claim(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, **RELEASED_CLAIM)
        successor = Task.objects.get(pk=task.pk)
        successor.claim(claimed_by="worker-B")

        attempt = _outcome_failure(task, _watchdog_breach(), phase=task.phase)

        successor.refresh_from_db()
        assert successor.status == Task.Status.CLAIMED
        assert attempt is not None
        assert "turns ceiling exceeded" in attempt.error
        assert not task.attempts.effective().exists()

    def test_a_rejected_result_cannot_exclude_its_own_attempt(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        attempt = record_result_envelope(task, {"late_interruption": True}, phase=task.phase)

        assert attempt.error
        assert task.attempts.effective().get() == attempt

    def test_a_later_park_of_a_requeued_row_is_kept(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        parked_until = timezone.now() + timedelta(hours=3)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, claimed_by="", not_before=parked_until)

        _outcome_failure(task, _lease_lost(), phase="shipping")

        row = Task.objects.get(pk=task.pk)
        assert row.status == Task.Status.PENDING
        assert row.not_before == parked_until
        assert row.failure_kind == ""

    def test_a_due_requeue_still_exhausts_its_park_budget(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), error="checkpoint_parked: lease lost", park_repeats=LEASE_LOSS_PARKS - 1
        )
        _reclaim(task)
        _outcome_failure(task, _lease_lost(), phase=task.phase)
        task.refresh_from_db()
        assert (task.status, task.failure_kind) == (Task.Status.FAILED, FailureKind.LEASE_LOST)

    def test_each_park_refuses_an_unstamped_claim(self) -> None:
        for kind in ("lease_lost", "checkpointed", "paused"):
            with self.subTest(kind=kind):
                task = self._task(state=Ticket.State.SELF_REVIEWED)
                Task.objects.filter(pk=task.pk).update(claimed_at=None)
                task.refresh_from_db()
                outcome = _lease_lost()
                outcome = replace(
                    outcome,
                    lease_lost=kind == "lease_lost",
                    checkpointed=kind == "checkpointed",
                    paused=kind == "paused",
                )
                _outcome_failure(task, outcome, phase=task.phase)
                task.refresh_from_db()
                assert task.status == Task.Status.CLAIMED

    def test_current_landing_evidence_survives_a_sweep(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.REVIEW_REQUESTED)
        _reclaim(task)
        _outcome_failure(task, _lease_lost(), phase=task.phase)
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_a_late_exit_leaves_the_operator_pause_resumable(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.PENDING, not_before=timezone.now() + timedelta(days=3650), **RELEASED_CLAIM
        )
        TaskAttempt.objects.create(task=task, error=operator_pause_reason("operator"))
        _outcome_failure(task, _lease_lost(), phase=task.phase)
        assert release_operator_pause(task)
        assert "An operator paused the previous run" in build_task_prompt(task)

    def test_a_replacement_claim_without_landing_is_left_alone(self) -> None:
        task = self._task(state=Ticket.State.SELF_REVIEWED)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING)
        replacement = Task.objects.get(pk=task.pk)
        replacement.claim(claimed_by="worker-B")
        interrupted = _lease_lost(agent_text="Prepared the release notes.")

        attempt = _outcome_failure(task, interrupted, phase="shipping")

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == replacement.claimed_by
        assert task.claimed_at == replacement.claimed_at
        assert attempt is not None
        assert attempt.exit_code == 0
        assert "Prepared the release notes." in attempt.result.get("summary", "")

    def test_a_watchdog_breach_on_a_landed_phase_still_fails(self) -> None:
        # Only a LOST LEASE is evidence about the lease rather than the work. A runtime /
        # turns ceiling breach is a real runaway and must stay a failure.
        task = self._task()

        attempt = _outcome_failure(task, _watchdog_breach(), phase="shipping")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.exit_code != 0
        assert task.status == Task.Status.FAILED


_INSTRUCTION = "Keep the public API stable"
_SESSION = "0f1e2d3c-4b5a-4968-8776-655443322110"


def _operator_steer(task_pk: int, text: str, *, command_id: str) -> ControlReceipt:
    facts = shared_registry().facts(task_pk)
    assert facts is not None
    fence = LiveFence(facts["attempt"], facts["generation"])
    return asyncio.run(shared_registry().steer(task_pk, text, command_id=command_id, wait=0.5, fence=fence))


def _runtime(renew_lease: Callable[[Task], None]) -> HeartbeatRuntime:
    return HeartbeatRuntime(
        watchdog=LoopWatchdog(max_runtime_seconds=10),
        heartbeat_interval=0.01,
        renew_lease=renew_lease,
        drain_reason=lambda: "",
        idle_policy=IdlePolicy(window_seconds=0.0),
    )


def _drive(task: Task, session: InterruptibleSession, renew_lease: Callable[[Task], None]) -> HarnessOutcome:
    harness = OneSessionHarness(session)
    with patch("teatree.core.overlay_loader.get_all_overlays", return_value={}):
        return asyncio.run(drive_with_heartbeat(task, "p", harness.options(), harness, runtime=_runtime(renew_lease)))


class TestALostLeaseResumesWithItsInstructions(TransactionTestCase):
    def _claimed_task(self) -> Task:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url="https://github.com/o/r/issues/6003")
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        claim(task, claimed_by="worker-A", lease_seconds=900)
        return task

    def test_a_steer_taken_before_the_lease_was_lost_reaches_the_next_brief(self) -> None:
        task = self._claimed_task()
        session = SteerableTestSession(_SESSION)

        def steer_then_lose_the_lease(claimed: Task) -> None:
            try:
                if not session.texts:
                    _operator_steer(claimed.pk, _INSTRUCTION, command_id="operator-1")
                    return
                _reclaim(claimed)
                claimed.renew_lease(lease_seconds=900)
            finally:
                close_thread_db_connections()

        outcome = _drive(task, session, steer_then_lose_the_lease)
        _outcome_failure(task, outcome, phase="coding")

        task.refresh_from_db()
        assert outcome.lease_lost is True
        assert task.status == Task.Status.PENDING
        assert task.failure_kind == ""
        brief = build_task_prompt(task)
        assert "operator-1" in brief
        assert _INSTRUCTION in brief
        assert "lost its lease" in brief

    def test_the_resumed_run_restates_the_earlier_instructions_after_a_compaction(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url="https://github.com/o/r/issues/6004")
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
        )
        SessionCommand.objects.create(
            command_id="operator-1", ticket=ticket, task=task, text=_INSTRUCTION, outcome="accepted_current_turn"
        )
        claim(task, claimed_by="worker-B", lease_seconds=900)
        session = CompactingTestSession(_SESSION)

        _drive(task, session, lambda _claimed: None)

        assert any(_INSTRUCTION in text for text in session.texts)

    def test_compaction_restates_the_id_and_entire_direction_at_the_input_limit(self) -> None:
        task = self._claimed_task()
        text = "é" * (MAX_INPUT_BYTES // 2)
        key = "x" * 128
        SessionCommand.objects.create(
            command_id=key, ticket=task.ticket, task=task, text=text, outcome="accepted_current_turn"
        )
        session = CompactingTestSession(_SESSION)

        _drive(task, session, lambda _claimed: None)

        assert any(f"[{key}] {text}" in restatement for restatement in session.texts)

    def test_the_displaced_controller_cannot_reserve_a_new_direction(self) -> None:
        task = self._claimed_task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, **RELEASED_CLAIM)
        Task.objects.get(pk=task.pk).claim(claimed_by="worker-B")
        sent = SessionCommand.reserve(task, _INSTRUCTION, "stale", "steer", queued=False)

        assert sent == "stale_command"
        assert not SessionCommand.objects.filter(command_id="stale").exists()

    def test_takeover_only_carries_words_the_displaced_harness_accepted(self) -> None:
        task = self._claimed_task()
        for key in ("taken", "refused"):
            assert SessionCommand.reserve(task, _INSTRUCTION, key, "steer", queued=False) is None
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, **RELEASED_CLAIM)
        successor = Task.objects.get(pk=task.pk)
        successor.claim(claimed_by="worker-B")

        assert SessionCommand.words_for_the_next_run(successor) == []
        SessionCommand.keep(task, _INSTRUCTION, command_id="taken", outcome="accepted_current_turn")
        SessionCommand.keep(task, _INSTRUCTION, command_id="refused", outcome="rejected")

        assert SessionCommand.objects.get(command_id="refused").outcome == "rejected"
        assert SessionCommand.words_for_the_next_run(successor) == [f"[taken] {_INSTRUCTION}"]
        assert f"[taken] {_INSTRUCTION}" in build_task_prompt(successor)

    def test_a_reserved_id_cannot_deliver_different_words_or_move_to_this_task(self) -> None:
        task = self._claimed_task()
        other = Task.objects.create(ticket=task.ticket, session=task.session, phase="testing")
        for key, owner, text in (("other-task", other, "Changed"), ("other-words", task, "Original")):
            SessionCommand.objects.create(task=owner, ticket=owner.ticket, text=text, command_id=key)
        session = SteerableTestSession(_SESSION)
        receipts: list[ControlReceipt] = []

        def send(claimed: Task) -> None:
            try:
                receipts.extend(
                    _operator_steer(claimed.pk, "Changed", command_id=key) for key in ("other-task", "other-words")
                )
                Task.objects.filter(pk=claimed.pk).update(status=Task.Status.PENDING, **RELEASED_CLAIM)
                claimed.renew_lease()
            finally:
                close_thread_db_connections()

        _drive(task, session, send)
        assert [receipt.outcome for receipt in receipts] == [ControlOutcome.REJECTED] * 2
        assert not session.texts

    def test_unavailable_directions_defer_the_drive(self) -> None:
        task = self._claimed_task()
        session = CompactingTestSession(_SESSION)
        with patch.object(SessionCommand, "words_for_the_next_run", side_effect=OperationalError("read failed")):
            outcome = _drive(task, session, lambda _claimed: None)
        assert outcome.checkpointed
        assert not session.texts

    def test_a_stale_park_never_clears_a_claim_won_while_it_was_recorded(self) -> None:
        task = self._claimed_task()
        _reclaim(task)
        rival_pid: Future[int] = Future()
        real_park = runner_interruption.record_park

        def claim_as_a_new_owner() -> None:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    row = cursor.fetchone()
                    assert row is not None
                    rival_pid.set_result(row[0])
                claim(Task.objects.get(pk=task.pk), claimed_by="worker-B", lease_seconds=900)
            finally:
                close_thread_db_connections()

        with ThreadPoolExecutor(max_workers=1) as pool:
            rivals: list[Future[None]] = []

            def park_while_a_new_owner_claims(
                parked: Task, *, reason: str, not_before: datetime, usage: AttemptUsage | None, options: ParkOptions
            ) -> TaskAttempt:
                rival = pool.submit(claim_as_a_new_owner)
                rivals.append(rival)
                pid = rival_pid.result(timeout=10)
                deadline = time.monotonic() + 10
                with connection.cursor() as cursor:
                    while True:
                        cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                        row = cursor.fetchone()
                        assert row is not None
                        if row[0]:
                            break
                        assert not rival.done(), "the rival wrote before the park"
                        assert time.monotonic() < deadline, "the rival did not reach the locked row"
                        time.sleep(0.01)
                return real_park(parked, reason=reason, not_before=not_before, usage=usage, options=options)

            with patch.object(runner_interruption, "record_park", park_while_a_new_owner_claims):
                _outcome_failure(task, _lease_lost(), phase="coding")
            rivals[0].result(timeout=10)

        task.refresh_from_db()
        assert task.claimed_by == "worker-B"
