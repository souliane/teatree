"""The lease sweeps must not reap a claim whose owner process is still executing it."""

import ast
import inspect
import os
import textwrap
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase, override_settings
from django.utils import timezone

import teatree.utils.singleton as singleton_mod
from teatree.core import loop_lease_liveness as liveness
from teatree.core.claim_liveness import driving
from teatree.core.forge_url import directive_impl_anchor
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, PLAN_STALE_PREFIX, FailureKind
from teatree.core.models import Session, Task, TaskAttempt, Ticket, WorkerGeneration, Worktree
from teatree.core.models import task as task_module
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.transition import TicketTransition
from teatree.utils.standing_conversation import factory_row_anchor
from tests._git_repo import make_git_repo
from tests.factories import planned_ticket
from tests.teatree_core.cleanup._shared import corrupt_index
from tests.teatree_core.test_claim_liveness import _READER_NS, pinned_reader_namespace

_LAPSED = timedelta(seconds=120)


class TestReplayAfterRetreat(TestCase):
    @pytest.fixture(autouse=True)
    def _workspace(self, tmp_path: Path) -> None:
        self.root = tmp_path

    def _completed(self, *, phase: str, state: str, attempted: bool = True) -> tuple[Ticket, Task]:
        ticket = planned_ticket(overlay="t3-teatree", state=state)
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase=phase,
            status=Task.Status.COMPLETED,
        )
        if attempted:
            attempt = TaskAttempt.objects.create(task=task)
            TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - timedelta(minutes=2))
        return ticket, task

    def test_rework_does_not_replay_completed_coding(self) -> None:
        ticket, task = self._completed(phase="coding", state=Ticket.State.PLAN_RECORDED)
        ticket.code(parent_task=task)
        ticket.save()
        ticket.rework()
        ticket.save()

        assert Task.objects.filter(ticket=ticket, phase="testing", status=Task.Status.PENDING).count() == 0
        assert Task.objects.filter(ticket=ticket).replay_orphaned_transitions() == 0
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert not Task.objects.filter(ticket=ticket, phase="testing", status=Task.Status.PENDING).exists()

    def test_rework_does_not_record_a_reviewing_wedge(self) -> None:
        ticket, _task = self._completed(phase="reviewing", state=Ticket.State.TESTED)
        ticket.rework()
        ticket.save()

        assert Task.objects.filter(ticket=ticket).replay_orphaned_transitions() == 0
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=f"fsm-wedge:{ticket.pk}:").exists()

    def test_self_review_retreat_does_not_record_a_reviewing_wedge(self) -> None:
        ticket, _task = self._completed(phase="reviewing", state=Ticket.State.TESTED)
        TicketTransition.objects.create(
            ticket=ticket,
            from_state=Ticket.State.TESTED,
            to_state=Ticket.State.CODED,
            triggered_by="address_self_review",
        )
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.CODED)

        Task.objects.filter(ticket=ticket).replay_orphaned_transitions()

        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=f"fsm-wedge:{ticket.pk}:").exists()

    def test_forward_edge_after_attempt_still_replays(self) -> None:
        ticket, _task = self._completed(phase="coding", state=Ticket.State.PLAN_RECORDED)
        TicketTransition.objects.create(
            ticket=ticket,
            from_state=Ticket.State.WORK_STARTED,
            to_state=Ticket.State.PLAN_RECORDED,
        )

        assert Task.objects.filter(ticket=ticket).replay_orphaned_transitions() == 1
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED

    def test_task_without_an_attempt_still_replays(self) -> None:
        ticket, _task = self._completed(phase="coding", state=Ticket.State.PLAN_RECORDED, attempted=False)
        TicketTransition.objects.create(
            ticket=ticket,
            from_state=Ticket.State.CODED,
            to_state=Ticket.State.WORK_STARTED,
        )

        assert Task.objects.filter(ticket=ticket).replay_orphaned_transitions() == 1
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED

    def test_a_completion_is_not_overtaken_by_an_older_completion_of_its_own_ticket(self) -> None:
        self._completed(phase="coding", state=Ticket.State.PLAN_RECORDED)
        later, older = self._completed(phase="reviewing", state=Ticket.State.PLAN_RECORDED)
        Task.objects.create(ticket=later, session=older.session, phase="coding", status=Task.Status.COMPLETED)

        assert Task.objects.replay_orphaned_transitions() == 2
        assert set(Ticket.objects.values_list("state", flat=True)) == {Ticket.State.CODED}

    def test_latest_attempt_after_retreat_still_replays(self) -> None:
        ticket, task = self._completed(phase="coding", state=Ticket.State.PLAN_RECORDED)
        edge = TicketTransition.objects.create(
            ticket=ticket,
            from_state=Ticket.State.CODED,
            to_state=Ticket.State.WORK_STARTED,
        )
        TicketTransition.objects.filter(pk=edge.pk).update(created_at=timezone.now() - timedelta(minutes=1))
        TaskAttempt.objects.create(task=task)

        assert Task.objects.filter(ticket=ticket).replay_orphaned_transitions() == 1
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED

    def test_an_unreadable_checkout_during_read_ahead_leaves_the_other_ticket_free_to_advance(self) -> None:
        self._replay_with_a_broken_checkout(phase="testing", state=Ticket.State.CODED, advanced=Ticket.State.TESTED)

    def test_an_unreadable_checkout_during_replay_leaves_the_other_ticket_free_to_advance(self) -> None:
        self._replay_with_a_broken_checkout(
            phase="coding", state=Ticket.State.PLAN_RECORDED, advanced=Ticket.State.CODED
        )

    def _replay_with_a_broken_checkout(self, *, phase: str, state: str, advanced: str) -> None:
        healthy, healthy_task = self._completed(phase=phase, state=state)
        damaged, damaged_task = self._completed(phase=phase, state=state)
        if phase == "testing":
            TaskAttempt.objects.filter(task__in=[damaged_task, healthy_task]).update(result={"tests_passed": 1})
        checkout = make_git_repo(self.root / "damaged")
        corrupt_index(checkout)
        Worktree.objects.create(ticket=damaged, overlay=damaged.overlay, repo_path=str(checkout), branch="main")

        assert Task.objects.filter(pk__in=[damaged_task.pk, healthy_task.pk]).replay_orphaned_transitions() == 1

        healthy.refresh_from_db()
        damaged.refresh_from_db()
        assert (damaged.state, healthy.state) == (state, advanced)


class LeaseSweepCase(TestCase):
    """A CLAIMED task whose lease lapsed — the state all three sweeps read as a dead worker."""

    def lapsed_claim(
        self,
        *,
        owner_pid: int | None = None,
        namespace: str = _READER_NS,
        driving_since: datetime | None = None,
        phase: str = "coding",
    ) -> Task:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR)
        now = timezone.now()
        return Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, overlay="test"),
            phase=phase,
            status=Task.Status.CLAIMED,
            claimed_by="headless-worker",
            claimed_at=now - _LAPSED,
            heartbeat_at=now - _LAPSED,
            lease_expires_at=now - _LAPSED,
            owner_pid=owner_pid,
            owner_pid_namespace=namespace if owner_pid is not None else "",
            owner_driving_since=driving_since,
        )

    def setUp(self) -> None:
        self.enterContext(pinned_reader_namespace())


class TestReclaimOrphanedClaims(LeaseSweepCase):
    @override_settings(MAX_PHASE_ITERATIONS=5)
    def test_restarted_worker_reclaims_only_phases_with_work_budget(self) -> None:
        coding = self.lapsed_claim(owner_pid=os.getpid() + 1)
        reviewing = self.lapsed_claim(owner_pid=os.getpid() + 1, phase="reviewing")
        exhausted = self.lapsed_claim(owner_pid=os.getpid() + 1, phase="reviewing")

        for error in (
            f"{CANCELLED_PREFIX}operator",
            f"{PLAN_STALE_PREFIX}base moved",
            "result_error: first",
            "result_error: second",
            "resume_refused: prior session unavailable",
        ):
            TaskAttempt.objects.create(task=coding, ended_at=timezone.now(), exit_code=1, error=error)
        TaskAttempt.objects.create(task=coding, ended_at=timezone.now(), exit_code=0)

        previous = None
        for index in range(5):
            previous = TaskAttempt.objects.create(
                task=reviewing,
                ended_at=timezone.now(),
                exit_code=1,
                error=f"route refusal {index}",
                fallback_from_attempt=previous,
            )
        TaskAttempt.objects.create(
            task=reviewing,
            ended_at=timezone.now(),
            exit_code=0,
            fallback_from_attempt=previous,
        )
        TaskAttempt.objects.create(task=reviewing, ended_at=timezone.now(), exit_code=1, error="api_credit: empty")

        for _ in range(4):
            TaskAttempt.objects.create(task=exhausted, ended_at=timezone.now(), exit_code=0)
        TaskAttempt.objects.create(task=exhausted, ended_at=timezone.now(), exit_code=1, error="api_credit: empty")
        TaskAttempt.objects.create(task=exhausted, ended_at=timezone.now(), exit_code=1, error="review refusal")

        assert Task.objects.reclaim_orphaned_claims() == 2
        for task in (coding, reviewing, exhausted):
            task.refresh_from_db()
        assert coding.status == reviewing.status == Task.Status.PENDING
        assert coding.reclaim_count == reviewing.reclaim_count == 1
        assert exhausted.status == Task.Status.CLAIMED

        assert Task.objects.reap_stale_claims() == 1
        exhausted.refresh_from_db()
        assert exhausted.status == Task.Status.FAILED
        assert (
            TaskAttempt.objects.filter(
                failure_kind=FailureKind.LEASE_EXPIRED, task__in=[coding, reviewing, exhausted]
            ).count()
            == 1
        )

    def test_a_claim_this_process_is_driving_is_not_returned_to_the_queue(self) -> None:
        """The duplicate-execution amplifier: re-queuing here is what a second agent claims."""
        task = self.lapsed_claim(owner_pid=os.getpid())

        with driving(task.pk):
            assert Task.objects.reclaim_orphaned_claims() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "headless-worker"
        assert task.owner_pid == os.getpid()

    def test_a_claim_nothing_is_driving_is_still_returned_to_the_queue(self) -> None:
        """A crashed job leaves this worker alive; recovery latency must not regress."""
        task = self.lapsed_claim(owner_pid=os.getpid())

        assert Task.objects.reclaim_orphaned_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.owner_pid is None
        assert task.owner_pid_namespace == ""

    def test_a_claim_driven_by_another_process_is_still_returned_to_the_queue(self) -> None:
        """No cross-process ``owner_driving_since`` marker: no evidence, lease-only verdict."""
        task = self.lapsed_claim(owner_pid=os.getpid() + 1)

        with driving(task.pk):
            assert Task.objects.reclaim_orphaned_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_a_claim_driving_in_the_loops_tick_subprocess_is_not_returned_to_the_queue(self) -> None:
        """Reclaim runs in the loops_tick subprocess in production.

        A different interpreter from the one that drives headless work — the in-memory
        ``driving`` registry (exercised above) is ALWAYS empty there. This is the
        regression this fix closes: an ``owner_driving_since`` marker + a provably alive
        owner pid must withhold the reap even with NOTHING entered in-process.
        """
        task = self.lapsed_claim(owner_pid=os.getpid() + 1, driving_since=timezone.now())

        with patch.object(singleton_mod, "pid_alive", lambda _pid: True):
            assert Task.objects.reclaim_orphaned_claims() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "headless-worker"

    def test_a_stale_driving_marker_from_a_dead_owner_is_still_returned_to_the_queue(self) -> None:
        """A crash that skips drive_claim's finally leaves a stuck marker.

        The pid check is what still lets a genuinely dead owner's row reclaim normally.
        """
        task = self.lapsed_claim(owner_pid=os.getpid() + 1, driving_since=timezone.now())

        with patch.object(singleton_mod, "pid_alive", lambda _pid: False):
            assert Task.objects.reclaim_orphaned_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.owner_driving_since is None


class TestABlankClaimIsAnOrphan(LeaseSweepCase):
    """A CLAIMED row with no owner, no session and no lease: no claim path writes one, so nothing is live."""

    def blank_claim(self, *, phase: str = "coding") -> Task:
        task = self.lapsed_claim(phase=phase)
        Task.objects.filter(pk=task.pk).update(
            claimed_by="", claimed_by_session="", claimed_at=None, heartbeat_at=None, lease_expires_at=None
        )
        return task

    def test_a_blank_claim_is_returned_to_the_queue_once(self) -> None:
        task = self.blank_claim()

        assert Task.objects.reclaim_orphaned_claims() == 1
        assert Task.objects.reclaim_orphaned_claims() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.reclaim_count == 1

    def test_a_live_claim_beside_it_is_left_with_its_owner(self) -> None:
        self.blank_claim()
        live = self.lapsed_claim()
        Task.objects.filter(pk=live.pk).update(lease_expires_at=timezone.now() + timedelta(minutes=10))

        assert Task.objects.reclaim_orphaned_claims() == 1
        assert Task.objects.reap_stale_claims() == 0

        live.refresh_from_db()
        assert live.status == Task.Status.CLAIMED
        assert live.claimed_by == "headless-worker"

    @override_settings(MAX_PHASE_ITERATIONS=1)
    def test_a_blank_claim_out_of_budget_is_failed_with_its_reason(self) -> None:
        task = self.blank_claim()
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="lease_lost: first")
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="lease_lost: second")

        assert Task.objects.reclaim_orphaned_claims() == 0
        assert Task.objects.reap_stale_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.LEASE_EXPIRED


class TestReapStaleClaims(LeaseSweepCase):
    def test_a_claim_this_process_is_driving_is_not_failed(self) -> None:
        """Otherwise what ``reclaim_orphaned_claims`` declined to re-queue this fails instead."""
        task = self.lapsed_claim(owner_pid=os.getpid())

        with driving(task.pk):
            assert Task.objects.reap_stale_claims() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert not TaskAttempt.objects.filter(task=task).exists()

    def test_a_claim_nothing_is_driving_is_still_failed_with_its_reason(self) -> None:
        task = self.lapsed_claim(owner_pid=os.getpid())

        assert Task.objects.reap_stale_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.owner_pid is None
        assert TaskAttempt.objects.filter(task=task).count() == 1

    def test_a_matching_pid_from_another_namespace_is_still_failed(self) -> None:
        """An equal integer in a foreign namespace is a collision, not this process."""
        task = self.lapsed_claim(owner_pid=os.getpid(), namespace="pid:[4026999999]")

        with driving(task.pk):
            assert Task.objects.reap_stale_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_a_claim_driving_in_the_loops_tick_subprocess_is_not_failed(self) -> None:
        """reap_stale_claims runs in the loops_tick subprocess in production.

        The in-memory ``driving`` registry is ALWAYS empty there. The regression this fix
        closes: an ``owner_driving_since`` marker + a provably alive owner pid must
        withhold the reap even with NOTHING entered in-process.
        """
        task = self.lapsed_claim(owner_pid=os.getpid() + 1, driving_since=timezone.now())

        with patch.object(singleton_mod, "pid_alive", lambda _pid: True):
            assert Task.objects.reap_stale_claims() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert not TaskAttempt.objects.filter(task=task).exists()

    def test_a_stale_driving_marker_from_a_dead_owner_is_still_failed(self) -> None:
        """A crash that skips drive_claim's finally leaves a stuck marker.

        The pid check is what still lets a genuinely dead owner's row reap normally.
        """
        task = self.lapsed_claim(owner_pid=os.getpid() + 1, driving_since=timezone.now())

        with patch.object(singleton_mod, "pid_alive", lambda _pid: False):
            assert Task.objects.reap_stale_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.owner_driving_since is None


@override_settings(MAX_PHASE_ITERATIONS=5)
class TestADeployCutClaimIsNotRefusedByTheIterationCap(LeaseSweepCase):
    RETIRED = "a" * 40
    FAILED = "b" * 40
    SERVING = "c" * 40

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(singleton_mod, "pid_alive", lambda _pid: False))

    def at_the_cap(self, generation: str, *, lease_live: bool) -> Task:
        task = self.lapsed_claim(owner_pid=os.getpid() + 1, driving_since=timezone.now())
        Ticket.objects.filter(pk=task.ticket_id).update(issue_url=f"https://example.com/issues/{task.ticket_id}")
        Task.objects.filter(pk=task.pk).update(
            claimed_generation=generation,
            lease_expires_at=timezone.now() + _LAPSED if lease_live else task.lease_expires_at,
        )
        for _ in range(5):
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0)
        return task

    def test_a_claim_of_a_retired_or_failed_generation_is_requeued_with_no_lease_expired_attempt(self) -> None:
        retiring = WorkerGeneration.objects.boot(self.RETIRED)
        retiring.begin_drain(deadline=timezone.now())
        retiring.retire()
        WorkerGeneration.objects.boot(self.FAILED).fail(reason="displaced outside the roller")
        claims = [self.at_the_cap(self.RETIRED, lease_live=True), self.at_the_cap(self.FAILED, lease_live=True)]

        assert Task.objects.reclaim_orphaned_claims() == 2
        assert Task.objects.reap_stale_claims() == 0

        for task in claims:
            task.refresh_from_db()
            assert (task.status, task.reclaim_count) == (Task.Status.PENDING, 1)
            assert not task.attempts.filter(error__startswith="lease_expired").exists()

    def test_the_checkout_of_a_run_a_deploy_ended_is_free_for_the_same_task_at_once(self) -> None:
        WorkerGeneration.objects.boot(self.RETIRED).fail(reason="displaced outside the roller")
        WorkerGeneration.objects.boot(self.SERVING)
        ended = self.at_the_cap(self.RETIRED, lease_live=True)
        lapsed = self.lapsed_claim(owner_pid=os.getpid() + 1)
        held = {"occupied_at": timezone.now(), "occupancy_expires_at": timezone.now() + timedelta(minutes=30)}
        for task in (ended, lapsed):
            session = Task.objects.get(pk=task.pk).claimed_by_session
            holder = {"occupied_by": f"task:{task.pk}", "occupied_by_session": session}
            Worktree.objects.create(
                ticket=task.ticket, overlay="test", repo_path="shop", branch="main", **holder, **held
            )

        assert Task.objects.reclaim_orphaned_claims() == 2

        assert set(Task.objects.waiting_for_admission().values_list("pk", flat=True)) == {ended.pk}

    def test_a_lapsed_lease_on_a_serving_generation_at_the_cap_is_still_failed(self) -> None:
        WorkerGeneration.objects.boot(self.SERVING)
        task = self.at_the_cap(self.SERVING, lease_live=False)

        assert Task.objects.reclaim_orphaned_claims() == 0
        assert Task.objects.reap_stale_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.LEASE_EXPIRED


@override_settings(MAX_PHASE_ITERATIONS=5)
class TestALoopTurnRowIsNotRefusedByTheIterationCap(LeaseSweepCase):
    def at_the_cap(self, issue_url: str) -> Task:
        task = self.lapsed_claim(owner_pid=os.getpid() + 1, phase="coordinating")
        Ticket.objects.filter(pk=task.ticket_id).update(issue_url=issue_url)
        for _ in range(5):
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0)
        return task

    def test_a_lapsed_lease_at_the_cap_requeues_the_standing_coordinator_and_fails_a_directives_ticket(self) -> None:
        resident = self.at_the_cap(factory_row_anchor(overlay="test", phase="coordinating"))
        deliverable = self.at_the_cap(directive_impl_anchor(5))

        assert Task.objects.reclaim_orphaned_claims() == 1
        assert Task.objects.reap_stale_claims() == 1

        resident.refresh_from_db()
        deliverable.refresh_from_db()
        assert (resident.status, resident.reclaim_count) == (Task.Status.PENDING, 1)
        assert deliverable.status == Task.Status.FAILED


class TestClaimStampsTheOwnerProcess(TestCase):
    """The claim writes are stamped by the real seam, so no namespace is pinned here."""

    def make_task(self) -> Task:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR)
        return Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, overlay="test"),
            phase="coding",
        )

    def test_claim_records_this_process(self) -> None:
        task = self.make_task()

        task.claim(claimed_by="headless-worker")

        task.refresh_from_db()
        assert task.owner_pid == os.getpid()
        assert task.owner_pid_namespace == liveness.reader_pid_namespace()

    def test_claim_next_pending_records_this_process(self) -> None:
        self.make_task()

        claimed = Task.objects.claim_next_pending(claimed_by="loop")

        assert claimed is not None
        assert claimed.owner_pid == os.getpid()

    def test_renew_lease_restamps_the_executing_process(self) -> None:
        """The renewing process IS the executor; a dispatcher-claimed row must not keep its pid."""
        task = self.make_task()
        task.claim(claimed_by="headless-worker")
        Task.objects.filter(pk=task.pk).update(owner_pid=1, owner_pid_namespace="pid:[4026999999]")

        task.renew_lease()

        task.refresh_from_db()
        assert task.owner_pid == os.getpid()
        assert task.owner_pid_namespace == liveness.reader_pid_namespace()

    def test_failing_a_task_releases_the_owner_stamp(self) -> None:
        task = self.make_task()
        task.claim(claimed_by="headless-worker")

        task.fail(reason="deliberate", by_holder=True)

        task.refresh_from_db()
        assert task.owner_pid is None
        assert task.owner_pid_namespace == ""


def _strings(node: ast.AST) -> set[str]:
    return {leaf.value for leaf in ast.walk(node) if isinstance(leaf, ast.Constant) and isinstance(leaf.value, str)}


def _phases_named(tree: ast.AST) -> set[str]:
    """Every phase literal *tree* tests ``phase`` against: ``==``, ``in`` a literal collection, or a ``match`` case."""
    named: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "phase":
            named |= {name for comparator in node.comparators for name in _strings(comparator)}
        if isinstance(node, ast.Match) and isinstance(node.subject, ast.Name) and node.subject.id == "phase":
            named |= {name for case in node.cases for name in _strings(case.pattern)}
    return named


def _phases_the_transition_names() -> set[str]:
    return _phases_named(ast.parse(textwrap.dedent(inspect.getsource(Task._apply_phase_transition))))


def test_the_pin_sees_equality_membership_and_match() -> None:
    planted = "if phase == 'a' or phase in {'b', 'c'}:\n    pass\nmatch phase:\n    case 'd' | 'e':\n        pass\n"

    assert _phases_named(ast.parse(planted)) == {"a", "b", "c", "d", "e"}


def test_every_phase_the_transition_names_is_in_the_advance_table() -> None:
    assert {"scoping", "planning", "reviewing"} <= set(task_module._PHASE_ADVANCES)
    assert _phases_the_transition_names() <= set(task_module._PHASE_ADVANCES)


def test_a_task_knows_from_the_table_whether_its_phase_can_advance_a_ticket() -> None:
    assert all(Task(phase=phase).advances_a_ticket for phase in task_module._PHASE_ADVANCES)
    assert Task(phase="review").advances_a_ticket
    assert not Task(phase="escalation_composing").advances_a_ticket
