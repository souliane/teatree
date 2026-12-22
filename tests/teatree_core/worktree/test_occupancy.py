"""Two agents must not both hold one checkout.

The guard the tests below pin is a compare-and-swap, so the assertions are on the
*decision* each acquisition returns — not on a post-condition the buggy code also
produces. Remove the ``grantable`` predicate from
:func:`teatree.core.worktree.occupancy.acquire` and every overlapping-acquisition
test here goes RED (both requesters win); a test asserting only "the row names
someone" would stay green against exactly that defect.
"""

import os
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.models.checkout_exit import mark_verified_checkout_run
from teatree.core.models.errors import LeaseLostError
from teatree.core.models.task_claim import drive_claim
from teatree.core.worktree.occupancy import (
    WorktreeOccupancyLostError,
    WorktreeOccupiedError,
    acquire,
    held_worktrees,
    occupancy_holder,
    occupy_ticket_checkout,
    refuse_if_ticket_checkout_occupied,
    release,
    renew_ticket_checkout,
    task_holder_id,
)
from teatree.utils.git import head_sha
from tests.factories import TaskFactory, TicketFactory, WorktreeFactory, merge_safe_review_verdict
from tests.teatree_core.models._shared import _init_repo_with_branch


class _OccupancyCase(TestCase):
    """One registered worktree with a real on-disk checkout dir."""

    def setUp(self) -> None:
        super().setUp()
        self.ticket = TicketFactory()
        self.checkout = Path(self.mktemp())
        self.worktree = WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(self.checkout)})

    def mktemp(self) -> str:
        import tempfile

        path = tempfile.mkdtemp()
        self.addCleanup(lambda: Path(path).exists() and Path(path).rmdir())
        return path

    def fresh(self) -> Worktree:
        return Worktree.objects.get(pk=self.worktree.pk)


class AcquireTests(_OccupancyCase):
    def test_second_overlapping_acquisition_is_refused(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1")
        with pytest.raises(WorktreeOccupiedError):
            acquire(self.fresh(), holder="task:2", holder_session="s2")

    def test_refusal_names_the_holder_and_the_release_command(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="session-abc")
        with pytest.raises(WorktreeOccupiedError) as caught:
            acquire(self.fresh(), holder="task:2", holder_session="s2")
        message = str(caught.value)
        assert "task:1" in message
        assert "session-abc" in message
        assert str(self.checkout) in message
        assert "worktree release-occupancy" in message
        assert caught.value.holder is not None
        assert caught.value.holder.holder == "task:1"

    def test_the_first_holder_keeps_the_claim_after_a_refusal(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1")
        with pytest.raises(WorktreeOccupiedError):
            acquire(self.fresh(), holder="task:2", holder_session="s2")
        held = occupancy_holder(self.fresh())
        assert held is not None
        assert held.holder == "task:1"

    def test_same_holder_reacquire_refreshes_rather_than_refuses(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1", lease_seconds=60)
        first = self.fresh().occupancy_expires_at
        acquire(self.fresh(), holder="task:1", holder_session="s1", lease_seconds=600)
        second = self.fresh().occupancy_expires_at
        assert first is not None
        assert second is not None
        assert second > first

    def test_a_different_session_of_the_same_holder_is_still_a_rival(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1")
        with pytest.raises(WorktreeOccupiedError):
            acquire(self.fresh(), holder="task:1", holder_session="s2")

    def test_a_lapsed_lease_is_grantable_to_the_next_requester(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1", lease_seconds=60)
        Worktree.objects.filter(pk=self.worktree.pk).update(occupancy_expires_at=timezone.now() - timedelta(seconds=1))
        acquire(self.fresh(), holder="task:2", holder_session="s2")
        held = occupancy_holder(self.fresh())
        assert held is not None
        assert held.holder == "task:2"

    def test_acquiring_writes_nothing_to_disk(self) -> None:
        before = sorted(p.name for p in self.checkout.iterdir())
        acquire(self.worktree, holder="task:1", holder_session="s1")
        with pytest.raises(WorktreeOccupiedError):
            acquire(self.fresh(), holder="task:2", holder_session="s2")
        assert self.checkout.is_dir()
        assert sorted(p.name for p in self.checkout.iterdir()) == before


class ReleaseTests(_OccupancyCase):
    def test_release_frees_the_checkout_for_the_next_requester(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1")
        assert release(self.fresh(), holder="task:1", holder_session="s1") is True
        assert occupancy_holder(self.fresh()) is None
        acquire(self.fresh(), holder="task:2", holder_session="s2")

    def test_a_foreign_release_never_steals_the_claim(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1")
        assert release(self.fresh(), holder="task:2", holder_session="s2") is False
        held = occupancy_holder(self.fresh())
        assert held is not None
        assert held.holder == "task:1"

    def test_releasing_an_unheld_checkout_is_a_no_op(self) -> None:
        assert release(self.worktree, holder="task:1", holder_session="s1") is False


class RenewTests(_OccupancyCase):
    def test_the_heartbeat_extends_this_holders_lease(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1", lease_seconds=60)
        first = self.fresh().occupancy_expires_at
        renew_ticket_checkout(self.ticket, holder="task:1", holder_session="s1", lease_seconds=600)
        second = self.fresh().occupancy_expires_at
        assert first is not None
        assert second is not None
        assert second > first

    def test_the_heartbeat_retakes_a_lease_that_lapsed_while_still_unclaimed(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1", lease_seconds=60)
        Worktree.objects.filter(pk=self.worktree.pk).update(occupancy_expires_at=timezone.now() - timedelta(seconds=1))
        renew_ticket_checkout(self.ticket, holder="task:1", holder_session="s1")
        held = occupancy_holder(self.fresh())
        assert held is not None
        assert held.holder == "task:1"

    def test_the_heartbeat_reports_the_loss_once_a_rival_took_over(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1", lease_seconds=60)
        Worktree.objects.filter(pk=self.worktree.pk).update(occupancy_expires_at=timezone.now() - timedelta(seconds=1))
        acquire(self.fresh(), holder="task:2", holder_session="s2")
        with pytest.raises(WorktreeOccupancyLostError, match=str(self.checkout)):
            renew_ticket_checkout(self.ticket, holder="task:1", holder_session="s1")

    def test_the_heartbeat_renews_its_recorded_claim_when_no_origin_names_the_checkout(self) -> None:
        self.ticket.repos = ["acme/widgets"]
        self.ticket.save(update_fields=["repos"])
        acquire(self.worktree, holder="task:1", holder_session="s1", lease_seconds=60)
        first = self.fresh().occupancy_expires_at
        renew_ticket_checkout(self.ticket, holder="task:1", holder_session="s1", lease_seconds=600)
        second = self.fresh().occupancy_expires_at
        assert first is not None
        assert second is not None
        assert second > first

    def test_the_heartbeat_mints_no_claim_for_a_ticket_with_no_checkout(self) -> None:
        Worktree.objects.filter(pk=self.worktree.pk).delete()
        renew_ticket_checkout(self.ticket, holder="task:1", holder_session="s1")
        assert held_worktrees() == []


class TicketCheckoutTests(_OccupancyCase):
    def test_the_context_manager_yields_the_checkout_and_releases_it(self) -> None:
        with occupy_ticket_checkout(self.ticket, holder="task:1", holder_session="s1") as path:
            assert path == str(self.checkout)
            with pytest.raises(WorktreeOccupiedError):
                acquire(self.fresh(), holder="task:2", holder_session="s2")
        assert occupancy_holder(self.fresh()) is None

    def test_the_claim_is_released_when_the_body_raises(self) -> None:
        sentinel = RuntimeError("boom")
        with (
            pytest.raises(RuntimeError, match="boom"),
            occupy_ticket_checkout(self.ticket, holder="task:1", holder_session="s1"),
        ):
            raise sentinel
        assert occupancy_holder(self.fresh()) is None

    def test_two_overlapping_ticket_requests_do_not_both_get_the_checkout(self) -> None:
        with (
            occupy_ticket_checkout(self.ticket, holder="task:1", holder_session="s1"),
            pytest.raises(WorktreeOccupiedError),
            occupy_ticket_checkout(self.ticket, holder="task:2", holder_session="s2"),
        ):
            pass

    def test_a_ticket_with_no_materialised_checkout_claims_nothing(self) -> None:
        bare = TicketFactory()
        with occupy_ticket_checkout(bare, holder="task:1", holder_session="s1") as path:
            assert path == ""


class MidRunCheckoutTests(TestCase):
    """A checkout that appears during the run is settled by the run's own exit."""

    def setUp(self) -> None:
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.checkout = Path(temporary.name) / "checkout"
        self.ticket = TicketFactory()
        self.task = TaskFactory(ticket=self.ticket, phase="coding")
        self.task.claim(claimed_by="task-worker")
        self.worktree = WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(self.checkout)})

    def run_to(
        self,
        finish: Callable[[Task], None],
        *,
        creates_checkout: bool = True,
        heartbeat: bool = True,
        held_at_exit: bool = False,
        table: ProcessTable | None = None,
    ) -> None:
        holder, session = task_holder_id(self.task), self.task.claimed_by_session
        table = table or ProcessTable(frozenset({self.checkout}) if held_at_exit else frozenset(), "/proc")
        with (
            patch(
                "teatree.core.worktree.occupancy.read_process_table",
                return_value=table,
            ),
            occupy_ticket_checkout(self.ticket, holder=holder, holder_session=session) as path,
            drive_claim(self.task),
        ):
            assert path == ""
            if creates_checkout:
                _init_repo_with_branch(self.checkout, branch="feature", commits_ahead=0)
                if heartbeat:
                    renew_ticket_checkout(self.ticket, holder=holder, holder_session=session)
                (self.checkout / "work.txt").write_text("the run's own edit\n")
            finish(self.task)

    def assert_released(self) -> None:
        finished = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(finished) is None
        assert "attested_state" not in finished.get_extra()
        task = Task.objects.get(pk=self.task.pk)
        assert (task.claimed_by, task.owner_pid) == ("", None)

    def test_completion_releases_a_checkout_taken_mid_run(self) -> None:
        self.run_to(lambda task: task.complete())
        self.assert_released()

    def test_terminal_release_does_not_retake_a_successors_checkout(self) -> None:
        def finish(task: Task) -> None:
            task.complete()
            acquire(self.worktree, holder="task:999", holder_session="rival")

        self.run_to(finish)
        holder = occupancy_holder(Worktree.objects.get(pk=self.worktree.pk))
        assert holder is not None
        assert (holder.holder, holder.holder_session) == ("task:999", "rival")

    def test_completion_does_not_renew_a_checkout_taken_by_a_rival(self) -> None:
        def finish(task: Task) -> None:
            acquire(self.worktree, holder="task:999", holder_session="rival")
            task.complete()

        self.run_to(finish, heartbeat=False)
        row = Worktree.objects.get(pk=self.worktree.pk)
        assert (row.occupied_by, row.occupied_by_session) == ("task:999", "rival")
        assert "attested_state" not in row.get_extra()

    def test_exit_does_not_renew_a_checkout_taken_by_a_rival(self) -> None:
        self.run_to(lambda task: acquire(self.worktree, holder="task:999", holder_session="rival"), heartbeat=False)
        row = Worktree.objects.get(pk=self.worktree.pk)
        assert (row.occupied_by, row.occupied_by_session) == ("task:999", "rival")

    def test_exit_claims_a_checkout_created_after_the_last_heartbeat_and_releases_a_verified_run(self) -> None:
        self.run_to(lambda task: (mark_verified_checkout_run(), task.complete()), heartbeat=False)
        self.assert_released()

    def test_a_verified_run_that_ends_still_claimed_frees_its_checkout_and_keeps_its_claim_for_the_sweep(
        self,
    ) -> None:
        def crash_before_the_terminal_write(task: Task) -> None:
            mark_verified_checkout_run()
            msg = "worker crashed before the terminal write"
            raise RuntimeError(msg)

        with pytest.raises(RuntimeError, match="worker crashed before the terminal write"):
            self.run_to(crash_before_the_terminal_write, heartbeat=False)

        assert occupancy_holder(Worktree.objects.get(pk=self.worktree.pk)) is None
        task = Task.objects.get(pk=self.task.pk)
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "task-worker"
        assert task.lease_expires_at is not None

    def test_a_read_only_run_never_takes_a_checkout_at_exit(self) -> None:
        self.task.phase = "reviewing"
        self.task.save(update_fields=["phase"])

        self.run_to(lambda task: mark_verified_checkout_run(), heartbeat=False, held_at_exit=True)
        assert occupancy_holder(Worktree.objects.get(pk=self.worktree.pk)) is None

    def test_a_released_terminal_task_does_not_renew_its_checkout_at_exit(self) -> None:
        with patch("teatree.core.worktree.occupancy.renew_ticket_checkout", wraps=renew_ticket_checkout) as renewed:
            self.run_to(lambda task: task.complete())
        renewed.assert_not_called()
        self.assert_released()

    def test_a_terminal_task_still_holding_its_checkout_renews_it_at_exit(self) -> None:
        with patch("teatree.core.worktree.occupancy.renew_ticket_checkout", wraps=renew_ticket_checkout) as renewed:
            self.run_to(lambda task: task.complete(), held_at_exit=True)
        renewed.assert_called_once()
        assert occupancy_holder(Worktree.objects.get(pk=self.worktree.pk)) is not None

    def test_a_read_only_completion_never_renews_a_free_checkout(self) -> None:
        self.task.phase = "reviewing"
        self.task.save(update_fields=["phase"])

        def finish(task: Task) -> None:
            task.complete_with_attempt(
                result={"review_verdict": merge_safe_review_verdict(head_sha(str(self.checkout)))}
            )

        with patch("teatree.core.worktree.occupancy.renew_ticket_checkout", wraps=renew_ticket_checkout) as renewed:
            self.run_to(finish, heartbeat=False)
        renewed.assert_not_called()
        assert Task.objects.get(pk=self.task.pk).status == Task.Status.COMPLETED

    def test_short_run_claims_its_new_checkout_before_completion(self) -> None:
        self.run_to(lambda task: task.complete(), heartbeat=False)
        self.assert_released()

    def test_read_only_completion_does_not_take_rivals_checkout(self) -> None:
        self.task.phase = "reviewing"
        self.task.save(update_fields=["phase"])

        def finish(task: Task) -> None:
            acquire(self.worktree, holder="task:999", holder_session="rival")
            task.complete_with_attempt(
                result={"review_verdict": merge_safe_review_verdict(head_sha(str(self.checkout)))}
            )

        self.run_to(finish, heartbeat=False)
        assert Task.objects.get(pk=self.task.pk).status == Task.Status.COMPLETED
        holder = occupancy_holder(Worktree.objects.get(pk=self.worktree.pk))
        assert holder is not None
        assert (holder.holder, holder.holder_session) == ("task:999", "rival")

    def test_changed_claim_session_does_not_attest_the_old_checkout_holder(self) -> None:
        _init_repo_with_branch(self.checkout, branch="feature", commits_ahead=0)
        holder, session = task_holder_id(self.task), self.task.claimed_by_session
        with (
            patch(
                "teatree.core.worktree.occupancy.read_process_table", return_value=ProcessTable(frozenset(), "/proc")
            ),
            occupy_ticket_checkout(self.ticket, holder=holder, holder_session=session),
            drive_claim(self.task),
        ):
            Task.objects.filter(pk=self.task.pk).update(claimed_by_session="new-session")
            self.task.claimed_by_session = "new-session"
            (self.checkout / "work.txt").write_text("the old holder's edit\n")
            self.task.complete()

        row = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(row) is None
        assert "attested_state" not in row.get_extra()

    def test_a_failed_run_releases_a_checkout_taken_mid_run(self) -> None:
        self.run_to(lambda task: task.fail_claimed(reason="result_error: harness ended"))
        self.assert_released()

    def test_agent_cancelled_failure_does_not_stop_checkout_processes(self) -> None:
        with patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes") as stop:
            self.run_to(lambda task: task.fail_claimed(reason="cancelled: agent ended the run"))
        stop.assert_not_called()
        assert Task.objects.get(pk=self.task.pk).failure_kind == "cancelled"

    def test_unverifiable_processes_prevent_exit_attestation(self) -> None:
        table = ProcessTable(frozenset(), "/proc", (), ("pid 7 is unreadable",))
        self.run_to(lambda task: task.complete(), table=table)

        row = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(row) is None
        assert "attested_state" not in row.get_extra()

    def test_a_run_that_never_gets_a_checkout_releases_its_claim_and_writes_no_row(self) -> None:
        self.run_to(lambda task: task.complete(), creates_checkout=False)
        assert Task.objects.get(pk=self.task.pk).claimed_by == ""
        row = Worktree.objects.get(pk=self.worktree.pk)
        assert row.occupied_by == ""
        assert "attested_state" not in row.get_extra()

    def test_a_held_exit_keeps_the_claim_and_records_nothing(self) -> None:
        self.run_to(lambda task: task.complete(), held_at_exit=True)
        row = Worktree.objects.get(pk=self.worktree.pk)
        assert row.occupied_by == task_holder_id(self.task)
        assert "deferred_exit" not in row.get_extra()
        assert "attested_state" not in row.get_extra()

    def test_an_own_process_survivor_keeps_the_claim(self) -> None:
        with patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", return_value=[object()]):
            self.run_to(lambda task: task.complete())
        row = Worktree.objects.get(pk=self.worktree.pk)
        assert row.occupied_by == task_holder_id(self.task)
        assert "deferred_exit" not in row.get_extra()

    def test_read_only_exit_records_no_deferred_proof(self) -> None:
        self.task.phase = "reviewing"
        self.task.save(update_fields=["phase"])
        self.run_to(
            lambda task: task.complete_with_attempt(
                result={"review_verdict": merge_safe_review_verdict(head_sha(str(self.checkout)))}
            ),
            held_at_exit=True,
        )
        row = Worktree.objects.get(pk=self.worktree.pk)
        assert "deferred_exit" not in row.get_extra()

    def transaction_depths_at_process_wait(self, finish: Callable[[Task], None]) -> list[int]:
        depths: list[int] = []

        def probe(_checkout: Path) -> tuple[()]:
            depths.append(len(connection.atomic_blocks))
            return ()

        with patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", side_effect=probe):
            self.run_to(finish)
        return depths

    def test_completion_waits_on_live_processes_before_opening_its_write_transaction(self) -> None:
        baseline = len(connection.atomic_blocks)

        assert self.transaction_depths_at_process_wait(lambda task: task.complete()) == [baseline]

    def test_a_recorded_result_waits_on_live_processes_before_opening_its_write_transaction(self) -> None:
        self.task.phase = "architectural_review"
        self.task.save(update_fields=["phase"])
        baseline = len(connection.atomic_blocks)

        depths = self.transaction_depths_at_process_wait(
            lambda task: record_result_envelope(task, {"summary": "reviewed"}, phase="architectural_review")
        )

        assert depths == [baseline]
        assert Task.objects.get(pk=self.task.pk).status == Task.Status.COMPLETED

    def test_cancel_before_completion_does_not_settle_or_attest(self) -> None:
        def finish(task: Task) -> None:
            Task.objects.get(pk=task.pk).fail(reason="cancelled: operator", by_holder=False)
            with (
                patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes") as wait,
                pytest.raises(LeaseLostError),
            ):
                task.complete()
            wait.assert_not_called()

        self.run_to(finish)
        row = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(row) is None
        assert "attested_state" not in row.get_extra()
        assert "deferred_exit" not in row.get_extra()

    def test_cancel_during_completion_wait_discards_the_attesting_settle(self) -> None:
        def cancel(_checkout: Path) -> tuple[()]:
            Task.objects.get(pk=self.task.pk).fail(reason="cancelled: operator", by_holder=False)
            return ()

        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", side_effect=cancel),
            pytest.raises(LeaseLostError),
        ):
            self.run_to(lambda task: task.complete())
        row = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(row) is None
        assert "attested_state" not in row.get_extra()
        assert "deferred_exit" not in row.get_extra()

    def test_cancel_during_a_survivor_wait_does_not_page_after_processes_end(self) -> None:
        def cancel(_checkout: Path) -> list[object]:
            Task.objects.get(pk=self.task.pk).fail(reason="cancelled: operator", by_holder=False)
            return [object()]

        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", side_effect=cancel),
            patch("teatree.core.worktree.occupancy.page_surviving_checkout") as page,
            pytest.raises(LeaseLostError),
        ):
            self.run_to(lambda task: task.complete())

        assert occupancy_holder(Worktree.objects.get(pk=self.worktree.pk)) is None
        page.assert_not_called()

    def test_cancel_during_failure_wait_is_not_overwritten(self) -> None:
        def cancel(_checkout: Path) -> tuple[()]:
            Task.objects.get(pk=self.task.pk).fail(reason="cancelled: operator", by_holder=False)
            return ()

        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", side_effect=cancel),
            pytest.raises(LeaseLostError),
        ):
            self.run_to(lambda task: task.fail_claimed(reason="result_error: harness ended"))
        task = Task.objects.get(pk=self.task.pk)
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == "cancelled"

    def test_blank_failure_reason_is_refused_before_checkout_settle(self) -> None:
        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes") as wait,
            pytest.raises(ValueError, match="non-blank"),
        ):
            self.run_to(lambda task: task.fail_claimed(reason=" "))
        wait.assert_not_called()

    def test_recorded_attempt_ends_before_its_checkout_wait(self) -> None:
        self.task.phase = "architectural_review"
        self.task.save(update_fields=["phase"])
        waited_at = []

        def observe(_checkout: Path) -> tuple[()]:
            waited_at.append(timezone.now())
            return ()

        with patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", side_effect=observe):
            self.run_to(
                lambda task: record_result_envelope(task, {"summary": "reviewed"}, phase="architectural_review")
            )
        assert waited_at
        assert self.task.attempts.latest("pk").ended_at <= waited_at[0]


class RefuseIfOccupiedTests(_OccupancyCase):
    def test_a_free_checkout_is_handed_over(self) -> None:
        refuse_if_ticket_checkout_occupied(self.ticket)

    def test_an_occupied_checkout_is_refused_naming_the_holder(self) -> None:
        acquire(self.worktree, holder="task:7", holder_session="s7")
        with pytest.raises(WorktreeOccupiedError, match="task:7"):
            refuse_if_ticket_checkout_occupied(self.ticket)

    def test_the_refusal_takes_no_claim_of_its_own(self) -> None:
        acquire(self.worktree, holder="task:7", holder_session="s7")
        with pytest.raises(WorktreeOccupiedError):
            refuse_if_ticket_checkout_occupied(self.ticket)
        held = occupancy_holder(self.fresh())
        assert held is not None
        assert held.holder == "task:7"

    def test_a_lapsed_claim_no_longer_refuses(self) -> None:
        acquire(self.worktree, holder="task:7", holder_session="s7", lease_seconds=60)
        Worktree.objects.filter(pk=self.worktree.pk).update(occupancy_expires_at=timezone.now() - timedelta(seconds=1))
        refuse_if_ticket_checkout_occupied(self.ticket)


class StaleFinishedHolderTests(_OccupancyCase):
    """A claim named by a Task that already finished self-heals rather than refuses.

    The two REAL terminal-status writers (``complete_claimed``, ``Task.fail``) now
    release inline; this covers every row that bypasses them (an out-of-process
    writer, an earlier row) via the self-heal in ``occupy_ticket_checkout`` and
    ``refuse_if_ticket_checkout_occupied``. Only a DEFINITIVE terminal ``Task.status``
    read triggers it — a live holder's claim must never be touched.
    """

    def test_occupy_ticket_checkout_self_heals_a_finished_holder(self) -> None:
        finished = TaskFactory(status=Task.Status.COMPLETED)
        acquire(self.worktree, holder=task_holder_id(finished), holder_session="s1")
        with occupy_ticket_checkout(self.ticket, holder="task:2", holder_session="s2") as path:
            assert path == str(self.checkout)
        assert occupancy_holder(self.fresh()) is None

    def test_occupy_ticket_checkout_still_refuses_a_live_holder(self) -> None:
        live = TaskFactory(status=Task.Status.PENDING)
        acquire(self.worktree, holder=task_holder_id(live), holder_session="s1")
        with (
            pytest.raises(WorktreeOccupiedError),
            occupy_ticket_checkout(self.ticket, holder="task:2", holder_session="s2"),
        ):
            pass
        held = occupancy_holder(self.fresh())
        assert held is not None
        assert held.holder == task_holder_id(live)

    def test_refuse_if_occupied_self_heals_a_finished_holder(self) -> None:
        finished = TaskFactory(status=Task.Status.FAILED)
        acquire(self.worktree, holder=task_holder_id(finished), holder_session="s1")
        refuse_if_ticket_checkout_occupied(self.ticket)
        assert occupancy_holder(self.fresh()) is None

    def test_refuse_if_occupied_still_refuses_a_live_holder(self) -> None:
        live = TaskFactory(status=Task.Status.CLAIMED)
        acquire(self.worktree, holder=task_holder_id(live), holder_session="s1")
        with pytest.raises(WorktreeOccupiedError, match=task_holder_id(live)):
            refuse_if_ticket_checkout_occupied(self.ticket)
        held = occupancy_holder(self.fresh())
        assert held is not None
        assert held.holder == task_holder_id(live)

    def test_a_non_task_holder_is_never_self_healed(self) -> None:
        acquire(self.worktree, holder="operator:someone", holder_session="s1")
        with pytest.raises(WorktreeOccupiedError):
            refuse_if_ticket_checkout_occupied(self.ticket)
        held = occupancy_holder(self.fresh())
        assert held is not None
        assert held.holder == "operator:someone"


class ContainerCheckoutExitTests(TestCase):
    """A row whose path holds other runs is never scanned for the exiting run's processes (exit SIGTERM'd every run)."""

    def setUp(self) -> None:
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve() / "home"
        self.workspace = self.home / "workspace"
        self.overlay_root = self.workspace / "t3-workspaces" / "overlay"
        self.sibling_run = self.overlay_root / "ticket-b" / "repo"
        self.sibling_run.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "T3_WORKSPACE_DIR": str(self.workspace)}))
        WorktreeFactory(extra={"worktree_path": str(self.sibling_run)})
        self.ticket = TicketFactory(state=Ticket.State.WORK_STARTED)
        self.task = TaskFactory(ticket=self.ticket, phase="coding")
        self.task.claim(claimed_by="task-worker")

    def complete_a_run_registered_at(self, checkout: Path, *, usable: bool = True) -> tuple[MagicMock, MagicMock]:
        checkout.mkdir(parents=True, exist_ok=True)
        worktree = WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(checkout)})
        sibling_alive = ProcessTable(frozenset({self.sibling_run}), "/proc")
        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=sibling_alive),
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", return_value=()) as finish,
            patch("teatree.core.worktree.occupancy.page_surviving_checkout") as page,
            occupy_ticket_checkout(
                self.ticket, holder=task_holder_id(self.task), holder_session=self.task.claimed_by_session
            ) as path,
            drive_claim(self.task),
        ):
            assert path == (str(checkout) if usable else "")
            if not usable:
                # Exercise exit of a run whose lease predates checkout validation.
                acquire(worktree, holder=task_holder_id(self.task), holder_session=self.task.claimed_by_session)
            self.task.complete()
        return finish, page

    def assert_released(self) -> None:
        assert not Worktree.objects.filter(ticket=self.ticket).exclude(occupied_by="").exists()

    def test_a_row_registered_at_the_home_directory_signals_nothing_and_releases(self) -> None:
        finish, page = self.complete_a_run_registered_at(self.home, usable=False)
        finish.assert_not_called()
        page.assert_not_called()
        self.assert_released()

    def test_a_row_holding_another_tickets_checkout_signals_nothing_and_releases(self) -> None:
        finish, page = self.complete_a_run_registered_at(self.overlay_root)
        finish.assert_not_called()
        page.assert_not_called()
        self.assert_released()

    def test_the_runs_own_checkout_is_still_settled(self) -> None:
        own = self.overlay_root / "ticket-a" / "repo"
        finish, page = self.complete_a_run_registered_at(own)
        finish.assert_called_once_with(own)
        page.assert_not_called()
        self.assert_released()


class HeldWorktreeReportTests(_OccupancyCase):
    def test_only_live_claims_are_reported(self) -> None:
        acquire(self.worktree, holder="task:7", holder_session="s7", lease_seconds=60)
        assert [holder.holder for _, holder in held_worktrees()] == ["task:7"]
        Worktree.objects.filter(pk=self.worktree.pk).update(occupancy_expires_at=timezone.now() - timedelta(seconds=1))
        assert held_worktrees() == []


class LivenessAgreementTests(_OccupancyCase):
    """``occupancy_holder`` and the CAS ``grantable`` predicate answer one question.

    They must be exact complements on every row state, because they drive opposite
    halves of the gate: ``grantable`` decides who gets the tree, ``occupancy_holder``
    decides whom the refusal path and the doctor report as holding it. A state where
    both say "free" is fine; one where the CAS grants while the reporter still names a
    holder refuses ``workspace ticket`` forever over a row every acquire would win —
    the never-lockout failure, reachable from any write that lands one column late.
    """

    def rival_wins(self) -> bool:
        try:
            acquire(self.fresh(), holder="task:rival", holder_session="s-rival")
        except WorktreeOccupiedError:
            return False
        return True

    def assert_complementary(self) -> None:
        held = occupancy_holder(self.fresh()) is not None
        assert held is not self.rival_wins()

    def test_an_unheld_row_is_grantable_and_reports_no_holder(self) -> None:
        self.assert_complementary()

    def test_a_live_claim_is_ungrantable_and_reports_its_holder(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1", lease_seconds=600)
        self.assert_complementary()

    def test_a_lapsed_claim_is_grantable_and_reports_no_holder(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1", lease_seconds=60)
        Worktree.objects.filter(pk=self.worktree.pk).update(occupancy_expires_at=timezone.now() - timedelta(seconds=1))
        self.assert_complementary()

    def test_a_claim_with_no_expiry_is_grantable_and_reports_no_holder(self) -> None:
        acquire(self.worktree, holder="task:1", holder_session="s1")
        Worktree.objects.filter(pk=self.worktree.pk).update(occupancy_expires_at=None)
        self.assert_complementary()


class HolderIdTests(TestCase):
    def test_the_task_holder_id_is_stable_and_qualified(self) -> None:
        task = TaskFactory()
        assert task_holder_id(task) == f"task:{task.pk}"
