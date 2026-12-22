from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents import runner
from teatree.agents.usage_window import record_park
from teatree.core import task_dispatch
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.factory.halted_retries import stuck_ticket_halt_signals
from teatree.core.modelkit.phases import PhaseCost
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import InvalidTransitionError, Task, TaskAttempt, Worktree
from teatree.core.models.task_claim import drive_claim
from teatree.core.models.task_repair import check_requeue_allowed
from teatree.core.models.task_repair_queries import phase_attempts
from teatree.core.worktree.checkout_fence import (
    claim_task_checkout_or_park,
    park_refused_checkout,
    park_task_checkout,
    verify_task_checkout,
    writes_checkout,
)
from teatree.core.worktree.occupancy import (
    WorktreeOccupiedError,
    acquire,
    occupancy_holder,
    occupy_ticket_checkout,
    refuse_if_ticket_checkout_occupied,
    release,
    task_holder_id,
)
from teatree.utils.git import run_strict
from tests.factories import TaskFactory, TicketFactory, WorktreeFactory
from tests.teatree_core._self_review_helpers import completed_self_review
from tests.teatree_core.models._shared import _init_repo_with_branch

if TYPE_CHECKING:
    pass

_CLEAR = ProcessTable(frozenset(), "/proc")
_VENUE_READ = "teatree.core.worktree.checkout_safety.read_process_table"


class CheckoutFenceTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.checkout = Path(temporary.name) / "checkout"
        _init_repo_with_branch(self.checkout, branch="feature", commits_ahead=0)
        self.ticket = TicketFactory()
        self.task = TaskFactory(ticket=self.ticket, phase="coding")
        self.worktree = WorktreeFactory(
            ticket=self.ticket, branch="feature", extra={"worktree_path": str(self.checkout)}
        )

    def _park_on_a_foreign_edit(self) -> None:
        verify_task_checkout(self.task, str(self.checkout))
        (self.checkout / "new.txt").write_text("foreign edit")
        attempt = claim_task_checkout_or_park(self.task)
        assert attempt is not None
        assert "uncommitted" in attempt.error

    def test_checkout_parks_do_not_spend_repair_budget(self) -> None:
        for _ in range(5):
            attempt = park_task_checkout(self.task, reason="foreign checkout state")
            assert attempt.error.startswith("checkout_parked:")
        assert phase_attempts(self.task) == []
        check_requeue_allowed(self.task)

    def test_a_checkout_park_is_not_a_usage_window_and_keeps_route_failures(self) -> None:
        failed = TaskAttempt.objects.create(
            task=self.task,
            ended_at=timezone.now(),
            exit_code=1,
            error="result_error: the run ended without a clean result",
            route_source_skill="t3:code",
            route_candidate_index=0,
        )
        attempt = park_task_checkout(self.task, reason="foreign checkout state")
        assert attempt.failure_kind != FailureKind.USAGE_LIMIT_PARKED
        assert self.task.attempts.failed_route_candidates("t3:code") == {0: failed.pk}

    def test_a_park_retries_at_the_holders_lease_expiry_or_thirty_minutes(self) -> None:
        before = timezone.now()
        park_task_checkout(self.task, reason="foreign checkout state")
        self.task.refresh_from_db()
        assert before + timedelta(minutes=29) < self.task.not_before <= timezone.now() + timedelta(minutes=30)

        held = acquire(self.worktree, holder="owner-terminal", holder_session="owner", lease_seconds=120)
        park_task_checkout(self.task, reason="held by the owner")
        self.task.refresh_from_db()
        assert self.task.not_before == held.expires_at

    def test_third_identical_park_halts_the_ticket_and_still_retries_within_thirty_minutes(self) -> None:
        for _ in range(3):
            park_task_checkout(self.task, reason="foreign checkout state")
        self.task.refresh_from_db()
        self.ticket.refresh_from_db()
        assert timezone.now() + timedelta(minutes=29) <= self.task.not_before <= timezone.now() + timedelta(minutes=30)
        assert self.ticket.extra["stuck_halt"]["reason"] == "checkout parked: foreign checkout state"
        assert len(stuck_ticket_halt_signals().signals) == 1

        park_task_checkout(self.task, reason="new checkout state")
        self.task.refresh_from_db()
        self.ticket.refresh_from_db()
        assert self.task.not_before <= timezone.now() + timedelta(minutes=30)
        assert "stuck_halt" not in self.ticket.extra
        assert not stuck_ticket_halt_signals().signals

    def test_repeated_park_behind_a_live_holder_does_not_record_a_halt(self) -> None:
        holder = acquire(self.worktree, holder="owner-terminal", holder_session="owner")
        for _ in range(3):
            park_task_checkout(self.task, reason="held by the owner", behind=holder)
        self.ticket.refresh_from_db()
        assert "stuck_halt" not in self.ticket.extra

    def test_repeated_park_behind_a_long_lease_retries_every_thirty_minutes(self) -> None:
        holder = acquire(self.worktree, holder="owner-terminal", holder_session="owner", lease_seconds=3 * 86400)
        for _ in range(9):
            before = timezone.now()
            park_task_checkout(self.task, reason="held by the owner", behind=holder)
            self.task.refresh_from_db()
            assert before + timedelta(minutes=30) <= self.task.not_before
            assert self.task.not_before <= timezone.now() + timedelta(minutes=30)

    def test_held_checkout_is_skipped_until_its_holder_releases_or_lapses(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.PENDING, admitted_at=None, not_before=None)
        waiting = Task.objects.waiting_for_admission().filter(pk=self.task.pk)
        assert waiting.exists()
        held = acquire(self.worktree, holder="task:other", holder_session="s1")
        assert not waiting.exists()
        assert release(self.worktree, holder=held.holder, holder_session=held.holder_session)
        assert waiting.exists()

        acquire(self.worktree, holder="task:other", holder_session="s1")
        assert not waiting.exists()
        Worktree.objects.filter(pk=self.worktree.pk).update(occupancy_expires_at=timezone.now() - timedelta(seconds=1))
        assert waiting.exists()

    def test_reaped_holder_does_not_hide_a_due_sibling_from_self_heal(self) -> None:
        holder = TaskFactory(ticket=self.ticket, phase="testing")
        acquire(self.worktree, holder=task_holder_id(holder), holder_session="s1")
        Task.objects.filter(pk=holder.pk).update(status=Task.Status.FAILED, owner_pid=None)
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.PENDING, admitted_at=None, not_before=None)

        assert Task.objects.waiting_for_admission().filter(pk=self.task.pk).exists()
        with occupy_ticket_checkout(self.ticket, holder=task_holder_id(self.task), holder_session="s2"):
            self.worktree.refresh_from_db()
            assert self.worktree.occupied_by == task_holder_id(self.task)

    def test_a_claim_takes_a_checkout_whose_holder_task_is_gone_instead_of_parking(self) -> None:
        holder = TaskFactory(ticket=self.ticket, phase="testing")
        acquire(self.worktree, holder=task_holder_id(holder), holder_session="s1")
        Task.objects.filter(pk=holder.pk).update(status=Task.Status.FAILED, owner_pid=None)

        with patch("teatree.core.worktree.occupancy.read_process_table", return_value=_CLEAR):
            parked = claim_task_checkout_or_park(self.task)

        self.worktree.refresh_from_db()
        assert parked is None
        assert self.worktree.occupied_by == task_holder_id(self.task)

    def test_manual_release_walks_a_due_sibling_hidden_by_checkout_hold(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.PENDING, admitted_at=None, not_before=None)
        held = acquire(self.worktree, holder="operator", holder_session="s1")
        assert not Task.objects.waiting_for_admission().filter(pk=self.task.pk).exists()

        with (
            patch.object(task_dispatch, "enqueue_execution") as enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            assert release(self.worktree, holder=held.holder, holder_session=held.holder_session)

        self.task.refresh_from_db()
        assert self.task.admitted_at is not None
        enqueue.assert_called_once_with(self.task.pk, self.task.phase)

    def test_releasing_holder_wakes_only_tasks_whose_newest_park_names_it(self) -> None:
        holder = TaskFactory(ticket=self.ticket, phase="shipping")
        sibling = TaskFactory(ticket=self.ticket, phase="testing")
        moved_on = TaskFactory(ticket=self.ticket, phase="debugging")
        held = acquire(self.worktree, holder=task_holder_id(holder), holder_session="s1")
        for task in (sibling, moved_on):
            task.claim(claimed_by="worker", claimed_by_session=f"s-{task.pk}")
            assert claim_task_checkout_or_park(task) is not None
        park_task_checkout(moved_on, reason="checkout differs from its attested state")
        park_task_checkout(self.task, reason="foreign checkout state")
        Task.objects.filter(pk=sibling.pk).update(admitted_at=timezone.now())
        with pytest.raises(InvalidTransitionError, match="parked until"):
            sibling.claim(claimed_by="worker", claimed_by_session="s3")

        released_at = timezone.now()
        with (
            patch.object(task_dispatch, "enqueue_execution") as enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            assert release(self.worktree, holder=held.holder, holder_session=held.holder_session)
        sibling.refresh_from_db()
        assert sibling.not_before is not None
        assert sibling.not_before <= timezone.now()
        assert sibling.admitted_at is not None
        assert sibling.admitted_at >= released_at
        enqueue.assert_called_once_with(sibling.pk, sibling.phase)
        sibling.claim(claimed_by="worker", claimed_by_session="s3")
        for still_parked in (moved_on, self.task):
            still_parked.refresh_from_db()
            assert still_parked.not_before is not None
            assert still_parked.not_before > timezone.now()

    def test_park_behind_a_holder_released_before_the_park_rearms_at_once(self) -> None:
        held = acquire(self.worktree, holder="task:other", holder_session="s1")
        assert release(self.worktree, holder=held.holder, holder_session=held.holder_session)
        park_task_checkout(self.task, reason="occupied before release", behind=held)
        self.task.refresh_from_db()
        assert self.task.not_before is not None
        assert self.task.not_before <= timezone.now()
        assert Task.objects.waiting_for_admission().filter(pk=self.task.pk).exists()

    def test_unknown_occupied_holder_rearms_when_checkout_is_free_without_notice(self) -> None:
        park_refused_checkout(self.task, WorktreeOccupiedError("checkout was occupied", holder=None))

        self.task.refresh_from_db()
        assert self.task.not_before is not None
        assert self.task.not_before <= timezone.now()

    def test_unknown_occupied_holder_stays_parked_if_checkout_is_still_held(self) -> None:
        acquire(self.worktree, holder="operator", holder_session="s1")

        park_refused_checkout(self.task, WorktreeOccupiedError("checkout was occupied", holder=None))

        self.task.refresh_from_db()
        assert self.task.not_before is not None
        assert self.task.not_before > timezone.now()

    def test_a_walk_admitting_at_the_still_held_by_seam_is_not_enqueued_twice(self) -> None:
        held = acquire(self.worktree, holder="task:other", holder_session="s1")
        concurrent: list[int] = []

        def release_and_admit_at_recheck(task: Task, behind: object) -> bool:
            assert behind == held
            assert release(self.worktree, holder=held.holder, holder_session=held.holder_session)
            concurrent.extend(task_dispatch.admit_waiting_tasks(at="concurrent walk"))
            return False

        with (
            patch("teatree.core.worktree.checkout_fence._still_held_by", side_effect=release_and_admit_at_recheck),
            patch.object(task_dispatch, "enqueue_execution") as enqueue,
        ):
            park_task_checkout(self.task, reason="occupied before admission", behind=held)
            admitted_at = Task.objects.get(pk=self.task.pk).admitted_at
            task_dispatch.admit_waiting_tasks(at="next walk")

        assert concurrent == [self.task.pk]
        assert admitted_at is not None
        enqueue.assert_called_once_with(self.task.pk, self.task.phase)

    def test_coalesced_park_refreshes_occupied_by_on_returned_attempt(self) -> None:
        held = acquire(self.worktree, holder="task:other", holder_session="s1")
        first = park_task_checkout(self.task, reason="occupied")
        repeated = park_task_checkout(self.task, reason="occupied", behind=held)
        assert repeated.pk == first.pk
        repeated.refresh_from_db()
        assert repeated.result["occupied_by"] == {"holder": held.holder, "session": held.holder_session}

    def test_refused_task_frees_its_seat_for_a_sibling_immediately(self) -> None:
        sibling = TaskFactory(ticket=self.ticket, phase="debugging")
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        Task.objects.filter(pk=sibling.pk).update(admitted_at=None)
        Task.objects.filter(pk=self.task.pk).update(admitted_at=timezone.now())
        assert Task.objects.expensive_lane_occupancy() == 1

        with (
            patch.object(task_dispatch, "enqueue_execution") as enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            park_task_checkout(self.task, reason="unattested checkout")

        assert Task.objects.expensive_lane_occupancy() == 1
        sibling.refresh_from_db()
        assert sibling.admitted_at is not None
        enqueue.assert_called_once_with(sibling.pk, sibling.phase)

    def test_parked_architectural_review_frees_its_reserved_seat_immediately(self) -> None:
        sibling = TaskFactory(phase="architectural_review")
        Task.objects.filter(pk=self.task.pk).update(phase="architectural_review")
        self.task.refresh_from_db()
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        Task.objects.filter(pk=sibling.pk).update(admitted_at=None)
        Task.objects.filter(pk=self.task.pk).update(admitted_at=timezone.now())
        assert Task.objects.lane_occupancy(PhaseCost.ARCHITECTURAL_REVIEW) == 1

        with (
            patch.object(task_dispatch, "enqueue_execution") as enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            park_task_checkout(self.task, reason="unattested checkout")

        sibling.refresh_from_db()
        assert sibling.admitted_at is not None
        enqueue.assert_called_once_with(sibling.pk, sibling.phase)

    def test_checkout_park_episode_resets_after_a_run_succeeds(self) -> None:
        first = park_task_checkout(self.task, reason="foreign checkout state")
        repeated = park_task_checkout(self.task, reason="foreign checkout state, again")
        TaskAttempt.objects.create(task=self.task, ended_at=timezone.now(), exit_code=0)
        renewed = park_task_checkout(self.task, reason="foreign checkout state")
        assert first.result["checkout_episode"] == repeated.result["checkout_episode"]
        assert first.result["checkout_episode"] != renewed.result["checkout_episode"]
        assert not self.task.deferred_questions.exists()

    def test_writing_phases_are_the_ones_with_write_tools(self) -> None:
        assert writes_checkout(TaskFactory(phase="retro"))
        assert writes_checkout(TaskFactory(phase="architectural_review"))
        assert not writes_checkout(TaskFactory(phase="reviewing"))

    def test_debugging_at_a_reviewed_head_on_an_attested_checkout_runs(self) -> None:
        debugging = TaskFactory(ticket=self.ticket, phase="debugging")
        verify_task_checkout(debugging, str(self.checkout))
        head = run_strict(repo=str(self.checkout), args=["rev-parse", "HEAD"])
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head)
        debugging.claim(claimed_by="worker", claimed_by_session="s1")
        with patch.object(runner, "_run_agent", return_value=Mock(spec=TaskAttempt)) as drive:
            runner.run_agent(debugging, phase="debugging", overlay_skill_metadata={})
        drive.assert_called_once()

    def test_a_run_whose_checkout_was_handed_to_another_holder_never_releases_it(self) -> None:
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        clear = ProcessTable(frozenset(), "/proc")
        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=clear),
            occupy_ticket_checkout(
                self.ticket, holder=task_holder_id(self.task), holder_session=self.task.claimed_by_session
            ),
            drive_claim(self.task),
        ):
            (self.checkout / "new.txt").write_text("run output")
            handed = Worktree.objects.get(pk=self.worktree.pk)
            assert release(handed, holder=task_holder_id(self.task), holder_session="s1")
            acquire(handed, holder="owner-terminal", holder_session="owner")
            self.task.complete()

        finished = Worktree.objects.get(pk=self.worktree.pk)
        held = occupancy_holder(finished)
        assert held is not None
        assert held.holder == "owner-terminal"
        assert "attested_state" not in finished.get_extra()

    def test_survivor_keeps_the_claim(self) -> None:
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        with (
            patch("teatree.core.worktree.occupancy.page_surviving_checkout") as page,
            patch(
                "teatree.core.worktree.occupancy.read_process_table",
                return_value=ProcessTable(frozenset({self.checkout}), "/proc"),
            ),
            occupy_ticket_checkout(
                self.ticket, holder=task_holder_id(self.task), holder_session=self.task.claimed_by_session
            ),
            drive_claim(self.task),
        ):
            (self.checkout / "new.txt").write_text("run output")
            self.task.complete()

        page.assert_called_once()

        finished = Worktree.objects.get(pk=self.worktree.pk)
        held = occupancy_holder(finished)
        assert held is not None
        assert held.holder == task_holder_id(self.task)
        assert "attested_state" not in finished.get_extra()
        with pytest.raises(WorktreeOccupiedError):
            refuse_if_ticket_checkout_occupied(self.ticket)
        with (
            pytest.raises(WorktreeOccupiedError),
            occupy_ticket_checkout(self.ticket, holder="task:999", holder_session="s2"),
        ):
            pass

    def test_a_finished_holder_whose_checkout_is_busy_is_not_self_healed(self) -> None:
        verify_task_checkout(self.task, str(self.checkout))
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        acquire(self.worktree, holder=task_holder_id(self.task), holder_session="")
        busy = ProcessTable(frozenset({self.checkout}), "/proc")
        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=busy),
            pytest.raises(WorktreeOccupiedError),
        ):
            refuse_if_ticket_checkout_occupied(self.ticket)
        refuse_if_ticket_checkout_occupied(self.ticket)

    def test_cancelled_run_releases_the_claim_and_records_no_attestation(self) -> None:
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        clear = ProcessTable(frozenset(), "/proc")
        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=clear),
            occupy_ticket_checkout(self.ticket, holder=task_holder_id(self.task), holder_session="s1"),
            drive_claim(self.task),
        ):
            (self.checkout / "partial.txt").write_text("half done")
            Task.objects.get(pk=self.task.pk).fail(reason="cancelled: owner stop", by_holder=False)
        finished = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(finished) is None
        assert "attested_state" not in finished.get_extra()

    def test_agent_cancelled_run_releases_the_claim_and_records_no_attestation(self) -> None:
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        clear = ProcessTable(frozenset(), "/proc")
        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=clear),
            occupy_ticket_checkout(self.ticket, holder=task_holder_id(self.task), holder_session="s1"),
            drive_claim(self.task),
        ):
            (self.checkout / "partial.txt").write_text("half done")
            self.task.fail(reason="cancelled: agent stop", by_holder=True)
        finished = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(finished) is None
        assert "attested_state" not in finished.get_extra()

    def test_process_wait_precedes_terminal_write(self) -> None:
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        clear = ProcessTable(frozenset(), "/proc")

        def settled(*_args: object, **_kwargs: object) -> tuple[()]:
            assert Task.objects.get(pk=self.task.pk).status == Task.Status.CLAIMED
            return ()

        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=clear),
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", side_effect=settled) as wait,
            patch("teatree.core.worktree.occupancy.page_surviving_checkout") as page,
            occupy_ticket_checkout(self.ticket, holder=task_holder_id(self.task), holder_session="s1"),
            drive_claim(self.task),
        ):
            self.task.complete()
        wait.assert_called_once()
        page.assert_not_called()
        assert occupancy_holder(Worktree.objects.get(pk=self.worktree.pk)) is None

    def test_a_pre_dispatch_park_releases_the_claim_and_records_no_attestation(self) -> None:
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        with occupy_ticket_checkout(self.ticket, holder=task_holder_id(self.task), holder_session="s1"):
            (self.checkout / "foreign.txt").write_text("not this run's work")
            record_park(self.task, reason="limit_parked: admission: window", not_before=timezone.now())
        finished = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(finished) is None
        assert "attested_state" not in finished.get_extra()

    def test_a_failing_run_waits_for_its_own_processes_before_its_terminal_write(self) -> None:
        self.task.claim(claimed_by="worker", claimed_by_session="s1")

        def settled(*_args: object, **_kwargs: object) -> tuple[()]:
            assert Task.objects.get(pk=self.task.pk).status == Task.Status.CLAIMED
            return ()

        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", side_effect=settled) as wait,
            occupy_ticket_checkout(self.ticket, holder=task_holder_id(self.task), holder_session="s1"),
            drive_claim(self.task),
        ):
            self.task.fail(reason="result_error: the run broke", by_holder=True)
        wait.assert_called_once()
        assert occupancy_holder(Worktree.objects.get(pk=self.worktree.pk)) is None

    def test_a_reaped_run_finishes_owned_processes_and_releases_the_claim(self) -> None:
        self.task.claim(claimed_by="worker", claimed_by_session="s1")
        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", return_value=()) as wait,
            occupy_ticket_checkout(self.ticket, holder=task_holder_id(self.task), holder_session="s1"),
            drive_claim(self.task),
        ):
            (self.checkout / "partial.txt").write_text("half done")
            Task.objects.get(pk=self.task.pk).fail(reason="lease_expired: reaped", by_holder=False)
        wait.assert_called_once_with(self.checkout)
        finished = Worktree.objects.get(pk=self.worktree.pk)
        assert occupancy_holder(finished) is None
        assert "attested_state" not in finished.get_extra()
