from datetime import timedelta
from pathlib import Path

import pytest
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from teatree.agents.runner_interruption import _record_checkpoint
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Session, Task, TaskAttempt, Ticket, WorkerGeneration
from teatree.core.models.task_claim import drive_claim
from teatree.core.repair_loop import MAX_REOFFERS, max_phase_iterations
from teatree.core.worktree.recovery_sweeps import run_boot_sweeps
from teatree.generation import GENERATION_ENV
from teatree.loop.drain import DrainOutcome, DrainPacing, drain_worker
from teatree.loop.tick import TickRequest, run_tick
from teatree.utils.standing_conversation import factory_row_anchor

N = "1" * 40
SUCCESSOR = "2" * 40
RETIRED = "3" * 40


class TestExpiredExecutingClaims(TestCase):
    @pytest.fixture(autouse=True)
    def environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FACTORY_GENERATION", N)

    def claim(self) -> Task:
        WorkerGeneration.objects.boot(N)
        ticket = Ticket.objects.create(overlay="t3-teatree")
        row = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        row.claim(claimed_by="worker-N", lease_seconds=900)
        Task.objects.filter(pk=row.pk).update(
            claimed_at=timezone.now() - timedelta(minutes=20),
            heartbeat_at=timezone.now() - timedelta(minutes=20),
            lease_expires_at=timezone.now() - timedelta(minutes=5),
        )
        row.refresh_from_db()
        return row

    def assert_executing_claim_blocks_drain(self, generation: str) -> None:
        row = self.claim()

        with drive_claim(row):
            report = drain_worker(timeout=0, generation=generation)

        assert report.outcome is DrainOutcome.GRACE_EXCEEDED
        assert report.still_claimed == [row.pk]

    def test_expired_lease_does_not_drain_while_its_owner_is_executing(self) -> None:
        self.assert_executing_claim_blocks_drain(N)

    def test_global_drain_waits_for_an_expired_executing_claim(self) -> None:
        self.assert_executing_claim_blocks_drain("")

    def test_expired_executing_claim_drains_only_after_checkpoint(self) -> None:
        row = self.claim()
        checkpoints = []

        def checkpoint(_seconds: float) -> None:
            checkpoints.append(_record_checkpoint(row, checkpoint="deploy: safe checkpoint", usage=None))

        with drive_claim(row):
            report = drain_worker(timeout=5, generation=N, pacing=DrainPacing(sleep=checkpoint))

        assert report.drained
        assert len(checkpoints) == 1
        row.refresh_from_db()
        assert row.status == Task.Status.PENDING

    def test_expired_claim_without_an_executing_owner_does_not_hold_the_drain(self) -> None:
        self.claim()

        assert drain_worker(timeout=0, generation=N).drained

    def test_global_drain_can_read_the_predecessor_schema_before_generation_migrations(self) -> None:
        row = self.claim()
        table = Task._meta.db_table
        quote = connection.ops.quote_name
        with connection.cursor() as cursor:
            # The claim's deferred foreign-key checks are still pending, and PostgreSQL alters no table until they run.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            constraints = connection.introspection.get_constraints(cursor, table)
            for name, constraint in constraints.items():
                if constraint["index"] and "claimed_generation" in constraint["columns"]:
                    cursor.execute(f"DROP INDEX {quote(name)}")
            cursor.execute(f"ALTER TABLE {quote(table)} DROP COLUMN claimed_generation")

        with drive_claim(row):
            report = drain_worker(timeout=0)

        assert report.outcome is DrainOutcome.GRACE_EXCEEDED
        assert report.still_claimed == [row.pk]


class TestARetiredGenerationsClaimsAreRequeuedAtOnce(TestCase):
    @pytest.fixture(autouse=True)
    def environment(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.environment = monkeypatch
        self.statusline = tmp_path / "statusline"

    def claim(self, generation: str, *, driven: bool, phase: str = "coding", issue_url: str = "") -> Task:
        self.environment.setenv(GENERATION_ENV, generation)
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=issue_url)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
        task.claim(claimed_by="worker-old", lease_seconds=900)
        if driven:
            Task.objects.filter(pk=task.pk).update(
                owner_pid=4242, owner_pid_namespace="pid:[the-old-pod]", owner_driving_since=timezone.now()
            )
        task.refresh_from_db()
        return task

    def successor_serves(self) -> None:
        WorkerGeneration.objects.boot(SUCCESSOR)
        self.environment.setenv(GENERATION_ENV, SUCCESSOR)

    def test_a_driven_claim_of_a_failed_or_retired_generation_is_requeued_by_the_first_sweep_with_its_lease_live(
        self,
    ) -> None:
        WorkerGeneration.objects.boot(N).fail(reason="displaced outside the roller")
        retiring = WorkerGeneration.objects.boot(RETIRED)
        retiring.begin_drain(deadline=timezone.now())
        self.successor_serves()
        claims = {
            "failed generation": self.claim(N, driven=True),
            "retired generation": self.claim(RETIRED, driven=True),
            "in-session claim": self.claim(N, driven=False),
            "blank generation": self.claim("", driven=True),
            "serving generation": self.claim(SUCCESSOR, driven=True),
        }
        retiring.retire()
        self.environment.setenv(GENERATION_ENV, SUCCESSOR)
        assert all(task.lease_expires_at and task.lease_expires_at > timezone.now() for task in claims.values())

        counts = run_boot_sweeps()

        assert {name: Task.objects.get(pk=task.pk).status for name, task in claims.items()} == {
            "failed generation": Task.Status.PENDING,
            "retired generation": Task.Status.PENDING,
            "in-session claim": Task.Status.CLAIMED,
            "blank generation": Task.Status.CLAIMED,
            "serving generation": Task.Status.CLAIMED,
        }
        assert (counts.reclaimed_claims, counts.reaped_claims) == (2, 0)

    def test_the_standing_coordinators_claim_with_a_spent_attempt_budget_is_requeued_by_the_first_sweep(self) -> None:
        WorkerGeneration.objects.boot(N).fail(reason="displaced outside the roller")
        self.successor_serves()
        task = self.claim(
            N,
            driven=True,
            phase="coordinating",
            issue_url=factory_row_anchor(overlay="t3-teatree", phase="coordinating"),
        )
        for _ in range(max_phase_iterations()):
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0)
        self.environment.setenv(GENERATION_ENV, SUCCESSOR)

        counts = run_boot_sweeps()

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert (counts.reclaimed_claims, counts.reaped_claims) == (1, 0)

    def test_a_displaced_claim_whose_owner_is_still_executing_stays_with_it(self) -> None:
        WorkerGeneration.objects.boot(N)
        task = self.claim(N, driven=False)
        WorkerGeneration.objects.get(sha=N).fail(reason="displaced outside the roller")
        self.successor_serves()

        with drive_claim(task):
            counts = run_boot_sweeps()

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert (counts.reclaimed_claims, counts.reaped_claims) == (0, 0)

    def test_a_review_cut_by_a_deploy_is_requeued_by_the_tick_and_never_failed_for_good(self) -> None:
        WorkerGeneration.objects.boot(N).fail(reason="displaced outside the roller")
        self.successor_serves()
        review = self.claim(N, driven=True, phase="reviewing")
        Task.objects.filter(pk=review.pk).update(lease_expires_at=timezone.now() - timedelta(minutes=5))
        self.environment.setenv(GENERATION_ENV, SUCCESSOR)

        report = run_tick(TickRequest(scanners=[]), statusline_path=self.statusline, colorize=False)

        review.refresh_from_db()
        assert not report.errors
        assert review.status == Task.Status.PENDING
        assert review.failure_kind == ""
        assert not review.attempts.filter(error__startswith="lease_expired").exists()

    def test_a_displaced_claim_with_no_re_offers_left_is_failed_naming_the_retired_generation(self) -> None:
        WorkerGeneration.objects.boot(N).fail(reason="displaced outside the roller")
        self.successor_serves()
        task = self.claim(N, driven=True)
        Task.objects.filter(pk=task.pk).update(reclaim_count=MAX_REOFFERS)
        self.environment.setenv(GENERATION_ENV, SUCCESSOR)

        counts = run_boot_sweeps()

        task.refresh_from_db()
        assert (counts.reclaimed_claims, counts.reaped_claims) == (0, 1)
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.LEASE_EXPIRED
        assert f"generation {N[:7]} that held this claim was retired" in task.failure_reason
        assert f"re-offered {MAX_REOFFERS} time(s)" in task.failure_reason
        assert "no re-offers left" not in task.failure_reason
        assert "without a heartbeat" not in task.failure_reason

    def test_a_reap_with_no_re_offer_sweep_before_it_says_so_instead_of_blaming_a_budget(self) -> None:
        WorkerGeneration.objects.boot(N).fail(reason="displaced outside the roller")
        self.successor_serves()
        task = self.claim(N, driven=True)
        for _ in range(max_phase_iterations()):
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0)
        self.environment.setenv(GENERATION_ENV, SUCCESSOR)

        assert Task.objects.reap_stale_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "no re-offer sweep ran first" in task.failure_reason
        assert "iteration cap" not in task.failure_reason
