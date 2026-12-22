"""The extracted ``task_claim.claim`` / ``task_claim.renew_lease`` compare-and-swaps.

The claim/lease helpers live in ``teatree.core.models.task_claim`` and the thin
``Task`` methods delegate to them. These tests call the module functions directly
(the public symbols the extraction introduced) so the CAS contract is pinned at
its own seam: a fresh row claims, a live-lease row is not stolen, a terminal row
is not re-claimed, an expired-lease orphan is reclaimable, and a heartbeat renews
only while this worker still owns the claim generation.
"""

from contextlib import ExitStack
from datetime import timedelta
from unittest import mock

import pytest
from django.db import OperationalError
from django.db.models.signals import post_save
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

import teatree.utils.singleton as singleton_mod
from teatree.core.admission import measured_runtime
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission.runtime_hooks import hooks
from teatree.core.claim_liveness import reset_driving_registry
from teatree.core.managers_admission import RunPlaces
from teatree.core.modelkit import db_retry
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX, FailureKind
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.models.errors import InvalidTransitionError, LeaseLostError
from teatree.core.models.task_claim import (
    COMPLETION_FIELDS,
    claim,
    claim_generation,
    complete_claimed,
    describe_lease_loss,
    drive_claim,
    fail_claimed,
    renew_lease,
)
from teatree.core.signals import _auto_enqueue_task
from tests._row_lock import lock_timeout_of, release_row_after
from tests.teatree_core.conftest import record_confirmed_merge_for_test


class TestClaim(TestCase):
    def _pending_task(self) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        return Task.objects.create(ticket=ticket, session=session, phase="coding")

    def test_claims_a_fresh_pending_row(self) -> None:
        task = self._pending_task()
        claim(task, claimed_by="worker", claimed_by_session="sess", lease_seconds=300)
        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "worker"
        assert task.claimed_by_session == "sess"
        assert task.lease_expires_at is not None

    def test_claims_a_start_task_with_twenty_live_pull_requests(self) -> None:
        for index in range(20):
            PullRequest.objects.record_opened(
                ticket=Ticket.objects.create(),
                url=f"https://github.com/example-org/example-repo/pull/{index + 3000}",
            )
        task = self._pending_task()

        claim(task, claimed_by="worker")

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED

    def test_claim_next_pending_returns_each_start_with_twenty_live_pull_requests(self) -> None:
        for index in range(20):
            PullRequest.objects.record_opened(
                ticket=Ticket.objects.create(),
                url=f"https://github.com/example-org/example-repo/pull/{index + 3300}",
            )
        starters = [self._pending_task() for _ in range(4)]

        with (
            mock.patch(
                "teatree.core.agent_admission.read_capacity",
                return_value=Decision(8, "headroom", 8, hold=False, inputs={}),
            ),
            mock.patch.object(
                measured_runtime, "_fresh_state", lambda now: {"count": 8, "decided_at": now, "reason": "headroom"}
            ),
            mock.patch.object(hooks, "capacity", return_value=RunPlaces(8)),
        ):
            claimed = [Task.objects.claim_next_pending(claimed_by="worker") for _ in starters]

        assert claimed == starters
        assert all(Task.objects.get(pk=task.pk).status == Task.Status.CLAIMED for task in starters)

    def test_live_claim_is_not_stolen(self) -> None:
        task = self._pending_task()
        claim(task, claimed_by="owner", lease_seconds=300)
        contender = Task.objects.get(pk=task.pk)
        with pytest.raises(InvalidTransitionError, match="already claimed"):
            claim(contender, claimed_by="thief", lease_seconds=300)
        contender.refresh_from_db()
        assert contender.claimed_by == "owner"

    def test_terminal_row_is_not_reclaimed(self) -> None:
        task = self._pending_task()
        claim(task, claimed_by="owner", lease_seconds=300)
        task.complete()
        revived = Task.objects.get(pk=task.pk)
        with pytest.raises(InvalidTransitionError, match="already finished"):
            claim(revived, claimed_by="thief", lease_seconds=300)

    def test_expired_lease_orphan_is_reclaimable(self) -> None:
        task = self._pending_task()
        claim(task, claimed_by="dead-owner", lease_seconds=300)
        Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - timedelta(minutes=5))
        orphan = Task.objects.get(pk=task.pk)
        claim(orphan, claimed_by="new-owner", claimed_by_session="fresh", lease_seconds=300)
        orphan.refresh_from_db()
        assert orphan.status == Task.Status.CLAIMED
        assert orphan.claimed_by == "new-owner"
        assert orphan.claimed_by_session == "fresh"


class TestDriveClaim(TestCase):
    """drive_claim's cross-process marker.

    Pairs the in-memory registry with a persisted, cross-process-visible
    ``owner_driving_since`` marker.
    """

    def _claimed_task(self) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        claim(task, claimed_by="worker", lease_seconds=300)
        return task

    def tearDown(self) -> None:
        reset_driving_registry()

    def test_sets_owner_driving_since_for_the_duration(self) -> None:
        task = self._claimed_task()
        with drive_claim(task):
            task.refresh_from_db()
            assert task.owner_driving_since is not None
        task.refresh_from_db()
        assert task.owner_driving_since is None

    def test_clears_owner_driving_since_even_when_the_drive_raises(self) -> None:
        task = self._claimed_task()
        boom = RuntimeError("drive died")
        with pytest.raises(RuntimeError, match="drive died"), drive_claim(task):
            raise boom
        task.refresh_from_db()
        assert task.owner_driving_since is None

    def test_an_older_drive_exiting_leaves_the_newer_drives_marker(self) -> None:
        task = self._claimed_task()
        first = timezone.now()
        second = first + timedelta(minutes=1)
        with ExitStack() as both, ExitStack() as older:
            with mock.patch("teatree.core.models.task_claim.timezone.now", return_value=first):
                older.enter_context(drive_claim(task))
            with mock.patch("teatree.core.models.task_claim.timezone.now", return_value=second):
                both.enter_context(drive_claim(task))
            older.close()
            task.refresh_from_db()
            assert task.owner_driving_since == second


class TestDriveClaimWaitsOutALockedClear(TransactionTestCase):
    def test_the_marker_is_cleared_after_the_lock_that_blocked_the_clear_lets_go(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="a"))
        claim(task, claimed_by="worker", lease_seconds=300)
        self.enterContext(lock_timeout_of(50))
        self.enterContext(mock.patch.multiple(db_retry, _FIRST_DELAY=0.02, _MAX_DELAY=0.05, _WAIT_BUDGET=3.0))

        with drive_claim(task):
            holder = release_row_after("teatree_task", task.pk, seconds=0.4)
        holder.join()

        task.refresh_from_db()
        assert task.owner_driving_since is None
        reset_driving_registry()


class TestRenewLease(TestCase):
    def _claimed_task(self, *, claimed_by: str = "worker") -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        claim(task, claimed_by=claimed_by, lease_seconds=300)
        return task

    def test_owner_renews_its_live_claim(self) -> None:
        task = self._claimed_task()
        before = task.lease_expires_at
        renew_lease(task, lease_seconds=600)
        task.refresh_from_db()
        assert before is not None
        assert task.lease_expires_at is not None
        assert task.lease_expires_at > before

    def test_stale_generation_raises_lease_lost(self) -> None:
        task = self._claimed_task(claimed_by="worker-A")
        worker_a = Task.objects.get(pk=task.pk)
        Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - timedelta(minutes=5))
        reclaimed = Task.objects.get(pk=task.pk)
        reclaimed.status = Task.Status.PENDING
        reclaimed.claimed_by = ""
        reclaimed.claimed_at = None
        reclaimed.lease_expires_at = None
        reclaimed.save()
        claim(reclaimed, claimed_by="worker-B", lease_seconds=300)
        with pytest.raises(LeaseLostError):
            renew_lease(worker_a, lease_seconds=600)


class TestCompleteClaimed(TestCase):
    """The completion half of the claim-generation CAS ``renew_lease`` guards the heartbeat with."""

    def _claimed_task(self, *, claimed_by: str = "worker") -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        claim(task, claimed_by=claimed_by, lease_seconds=300)
        return task

    def test_writes_no_field_a_rolled_back_completion_could_not_put_back(self) -> None:
        task = self._claimed_task()
        before = {field.attname: getattr(task, field.attname) for field in Task._meta.concrete_fields}

        complete_claimed(task, result_artifact_path="artifact.md")

        written = {name for name, value in before.items() if getattr(task, name) != value}
        assert written
        assert written <= set(COMPLETION_FIELDS)

    def test_the_owner_completes_and_hands_the_claim_back(self) -> None:
        task = self._claimed_task()

        complete_claimed(task, result_artifact_path="artifact.md")

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert task.claimed_by == ""
        assert task.result_artifact_path == "artifact.md"

    def test_an_expired_owner_cannot_complete_the_rivals_task(self) -> None:
        task = self._claimed_task(claimed_by="worker-A")
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.PENDING, claimed_by="", claimed_at=None, lease_expires_at=None
        )
        rival = Task.objects.get(pk=task.pk)
        claim(rival, claimed_by="worker-B", lease_seconds=300)

        with pytest.raises(LeaseLostError):
            complete_claimed(task, result_artifact_path="")

        rival.refresh_from_db()
        assert rival.status == Task.Status.CLAIMED
        assert rival.claimed_by == "worker-B"

    def test_a_stale_owner_cannot_complete_through_the_task_method(self) -> None:
        task = self._claimed_task(claimed_by="worker-A")
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.PENDING, claimed_by="", claimed_at=None, lease_expires_at=None
        )
        claim(Task.objects.get(pk=task.pk), claimed_by="worker-B", lease_seconds=300)

        with pytest.raises(LeaseLostError):
            task.complete()

        assert Task.objects.get(pk=task.pk).status == Task.Status.CLAIMED


class TestFailClaimed(TestCase):
    """The failure half of the same generation guard ``complete_claimed`` puts on completion.

    ``Task.fail`` had none, so a worker whose lease lapsed mid-run could land a FAILED
    verdict — and burn the repair-loop budget — on the unit its successor was executing.
    """

    def _claimed_task(self, *, claimed_by: str = "worker-A") -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        claim(task, claimed_by=claimed_by, lease_seconds=300)
        return task

    def test_the_owner_fails_its_own_task(self) -> None:
        task = self._claimed_task()

        fail_claimed(task, reason="the coder gave up")

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_reason == "the coder gave up"

    def test_an_expired_owner_cannot_fail_the_rivals_task(self) -> None:
        task = self._claimed_task(claimed_by="worker-A")
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.PENDING, claimed_by="", claimed_at=None, lease_expires_at=None
        )
        claim(Task.objects.get(pk=task.pk), claimed_by="worker-B", lease_seconds=300)

        with pytest.raises(LeaseLostError):
            fail_claimed(task, reason="stale verdict")

        rival = Task.objects.get(pk=task.pk)
        assert rival.status == Task.Status.CLAIMED
        assert rival.claimed_by == "worker-B"


class TestTerminalizingAKeptClaimGeneration(TestCase):
    """A live-owner third-party fail keeps the claim fields; only the holder is refused over it."""

    def _task(self) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        return Task.objects.create(ticket=ticket, session=session, phase="coding")

    def _holder_after_a_third_party_fail(self) -> Task:
        holder = self._task()
        claim(holder, claimed_by="worker-A", claimed_by_session="sess-A", lease_seconds=300)
        with mock.patch.object(singleton_mod, "pid_alive", return_value=True):
            Task.objects.get(pk=holder.pk).fail(reason="test: cancelled by an operator", by_holder=False)
        return holder

    def test_the_holder_cannot_complete_over_the_cancel(self) -> None:
        holder = self._holder_after_a_third_party_fail()

        with pytest.raises(LeaseLostError):
            holder.complete()

        assert Task.objects.get(pk=holder.pk).status == Task.Status.FAILED

    def test_the_holder_cannot_fail_over_the_cancel(self) -> None:
        holder = self._holder_after_a_third_party_fail()

        with pytest.raises(LeaseLostError):
            holder.fail_claimed(reason="the coder gave up")

        assert Task.objects.get(pk=holder.pk).failure_reason == "test: cancelled by an operator"

    def test_the_holder_cannot_complete_a_reopened_row(self) -> None:
        holder = self._holder_after_a_third_party_fail()
        Task.objects.get(pk=holder.pk).reopen()

        with pytest.raises(LeaseLostError):
            holder.complete()

        assert Task.objects.get(pk=holder.pk).status == Task.Status.PENDING

    def test_a_fresh_read_completes_the_cancelled_row(self) -> None:
        holder = self._holder_after_a_third_party_fail()

        Task.objects.get(pk=holder.pk).complete()

        assert Task.objects.get(pk=holder.pk).status == Task.Status.COMPLETED

    def test_a_never_claimed_row_completes(self) -> None:
        task = self._task()

        task.complete()

        assert Task.objects.get(pk=task.pk).status == Task.Status.COMPLETED


class TestClaimGeneration(TestCase):
    """The token an out-of-process claimer proves its generation with."""

    def _claimed_task(self) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        claim(task, claimed_by="worker-A", lease_seconds=300)
        return task

    def test_an_unclaimed_row_has_no_generation(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")

        assert claim_generation(task) == ""

    def test_a_re_claim_mints_a_new_generation(self) -> None:
        task = self._claimed_task()
        first = claim_generation(task)
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.PENDING, claimed_by="", claimed_at=None, lease_expires_at=None
        )
        reclaimed = Task.objects.get(pk=task.pk)
        claim(reclaimed, claimed_by="worker-A", lease_seconds=300)

        assert claim_generation(reclaimed) != first

    def test_a_fresh_read_of_the_same_claim_reproduces_the_token(self) -> None:
        task = self._claimed_task()

        assert claim_generation(Task.objects.get(pk=task.pk)) == claim_generation(task)


class TestDescribeLeaseLoss(TestCase):
    """A lost lease names what ACTUALLY took the claim.

    "re-claimed by another worker" was recorded unconditionally, so a self-inflicted
    reclaim — the worker's own ``reclaim_orphaned_claims`` sweep requeueing a task whose
    starved heartbeat let the lease lapse — sent the operator hunting for a competing
    worker that does not exist.
    """

    def _claimed_task(self, *, claimed_by: str = "worker-A") -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="shipping")
        claim(task, claimed_by=claimed_by, lease_seconds=300)
        return task

    def test_a_refused_renewal_names_only_the_claim_fields_that_moved(self) -> None:
        for changes in (
            {"claimed_by_session": "new-session"},
            {"claimed_at": timezone.now() + timedelta(seconds=1)},
            {"claimed_by": "worker-B", "claimed_by_session": "new-session"},
            {"status": Task.Status.COMPLETED},
        ):
            with self.subTest(changes=changes):
                task = self._claimed_task()
                Task.objects.filter(pk=task.pk).update(**changes)
                with pytest.raises(LeaseLostError) as caught:
                    task.renew_lease()
                reason = str(caught.value)
                assert reason.startswith(f"lease lost for task {task.pk}:")
                assert reason.endswith(f"changed fields: {', '.join(changes)}")
                if "claimed_by_session" in changes:
                    assert "same worker" not in reason
                task.refresh_from_db()
                assert all(getattr(task, name) == value for name, value in changes.items())

    def test_readback_that_matches_again_does_not_invent_a_reclaimer(self) -> None:
        assert "matches the original claim" in describe_lease_loss(self._claimed_task())

    def test_a_requeued_row_reads_as_an_in_process_reclaim(self) -> None:
        task = self._claimed_task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, claimed_by="", claimed_at=None)

        reason = describe_lease_loss(task)

        assert "in-process" in reason
        assert "re-claimed by a competing worker" not in reason

    def test_a_re_claim_by_the_same_worker_reads_as_in_process(self) -> None:
        task = self._claimed_task(claimed_by="worker-A")
        Task.objects.filter(pk=task.pk).update(claimed_at=timezone.now() + timedelta(seconds=1))

        reason = describe_lease_loss(task)

        assert "in-process" in reason

    def test_a_rival_worker_is_named_as_a_competing_worker(self) -> None:
        task = self._claimed_task(claimed_by="worker-A")
        Task.objects.filter(pk=task.pk).update(claimed_by="worker-B")

        reason = describe_lease_loss(task)

        assert "competing worker" in reason
        assert "worker-B" in reason

    def test_a_terminal_row_names_its_terminal_status(self) -> None:
        task = self._claimed_task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

        assert "completed" in describe_lease_loss(task)

    def test_every_reason_keeps_the_lease_lost_phrase_the_taxonomy_keys_on(self) -> None:
        # ``stuck_loop: lease lost`` is what classify_failure() matches on for
        # FailureKind.LEASE_LOST — a reworded reason must not fall out of the taxonomy.
        task = self._claimed_task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING, claimed_by="")

        assert describe_lease_loss(task).startswith(f"lease lost for task {task.pk}:")

    def test_a_deleted_row_says_so_rather_than_naming_a_reclaimer(self) -> None:
        task = self._claimed_task()
        Task.objects.filter(pk=task.pk).delete()

        assert "no longer exists" in describe_lease_loss(task)

    def test_an_unreadable_row_degrades_instead_of_raising(self) -> None:
        # The read-back contends with the very writer that reclaimed the row, so a lock
        # error here is the EXPECTED failure. Raising it would escape the caller's
        # `except LeaseLostError`, the heartbeat's generic handler would log and keep
        # driving, and the abort would be lost — two drivers on one unit.
        task = self._claimed_task()
        locked = OperationalError("canceling statement due to lock timeout")
        with mock.patch.object(Task.objects, "filter", side_effect=locked):
            reason = describe_lease_loss(task)

        assert reason.startswith(f"lease lost for task {task.pk}:")
        assert "could not be read back" in reason
        assert "OperationalError" in reason


class TestTakingAClaimClearsThePreviousDriveMarker(TestCase):
    """A claim TAKE stamps this process as the owner, so it must not inherit the last one's marker.

    ``owner_driving_since`` paired with the NEW owner's live pid reads as "this process is
    driving it" to ``owner_is_executing`` — before the new holder has entered ``drive_claim``
    at all — so every sweep withholds its reap on evidence about a run that already ended.
    """

    def _task_with_a_stale_marker(self) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        Task.objects.filter(pk=task.pk).update(owner_driving_since=timezone.now() - timedelta(hours=1))
        return Task.objects.get(pk=task.pk)

    def test_the_single_row_claim_clears_it(self) -> None:
        task = self._task_with_a_stale_marker()

        claim(task, claimed_by="worker", lease_seconds=300)

        assert Task.objects.get(pk=task.pk).owner_driving_since is None

    def test_the_queryset_claim_clears_it(self) -> None:
        task = self._task_with_a_stale_marker()

        claimed = Task.objects.claim_next_pending(claimed_by="worker")

        assert claimed is not None
        assert Task.objects.get(pk=task.pk).owner_driving_since is None


class TestClaimStampsTheGeneration(TestCase):
    _SHA = "d" * 40

    def _pending_task(self) -> Task:
        ticket = Ticket.objects.create()
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def test_claim_records_the_claiming_generation(self) -> None:
        task = self._pending_task()

        with mock.patch.dict("os.environ", {"FACTORY_GENERATION": self._SHA}):
            claim(task, claimed_by="w")

        task.refresh_from_db()
        assert task.claimed_generation == self._SHA

    def test_claim_next_pending_records_the_claiming_generation(self) -> None:
        task = self._pending_task()

        with mock.patch.dict("os.environ", {"FACTORY_GENERATION": self._SHA}):
            Task.objects.claim_next_pending(claimed_by="w")

        task.refresh_from_db()
        assert task.claimed_generation == self._SHA

    def test_a_legacy_claim_records_no_generation(self) -> None:
        task = self._pending_task()
        Task.objects.filter(pk=task.pk).update(claimed_generation=self._SHA)
        task.refresh_from_db()

        with mock.patch.dict("os.environ", {"FACTORY_GENERATION": ""}):
            claim(task, claimed_by="w")

        task.refresh_from_db()
        assert task.claimed_generation == ""


class TestAClaimRefusesATaskItsTicketNoLongerNeeds(TestCase):
    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def _task(self, state: str, phase: str = "testing", *, overlay: str = "") -> Task:
        ticket = Ticket.objects.create(state=state, overlay=overlay)
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)

    def test_a_testing_task_on_a_merged_ticket_is_refused_with_its_reason_and_stays_pending(self) -> None:
        task = self._task(Ticket.State.MERGED)

        with pytest.raises(InvalidTransitionError, match=r"no longer needed: superseded: the ticket is merged"):
            claim(task, claimed_by="worker")

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_a_phase_the_rule_does_not_know_is_claimed_on_a_merged_ticket(self) -> None:
        task = self._task(Ticket.State.MERGED, phase="escalation_composing")

        claim(task, claimed_by="worker")

        assert task.status == Task.Status.CLAIMED

    def test_the_unknown_overlay_cleanup_still_claims_the_row_it_terminalizes(self) -> None:
        task = self._task(Ticket.State.MERGED, overlay="gone")

        claim(task, claimed_by="drain-poison", cleanup_unknown_overlay=True)

        assert task.status == Task.Status.CLAIMED


class TestARunWhoseTicketMovedOnCompletesAsSuperseded(TestCase):
    def test_a_claimed_testing_run_finishing_after_the_merge_lands_superseded_and_leaves_the_ticket_merged(
        self,
    ) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.CODED)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="testing")
        claim(task, claimed_by="worker")
        record_confirmed_merge_for_test(ticket)
        ticket.reconcile_merged()
        ticket.save()
        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED

        task.complete()

        task.refresh_from_db()
        ticket.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.SUPERSEDED
        assert (
            task.failure_reason
            == f"{SUPERSEDED_PREFIX}the run finished, but the ticket is merged; its work is finished"
        )
        assert ticket.state == Ticket.State.MERGED

    def test_a_run_of_a_phase_the_rule_does_not_know_completes_on_a_merged_ticket(self) -> None:
        ticket = Ticket.objects.create(state=Ticket.State.MERGED)
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="escalation_composing"
        )
        claim(task, claimed_by="worker")

        task.complete()

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
