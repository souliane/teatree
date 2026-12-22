"""Tests for ``teatree.loop.phases.orchestrate`` — the measured fan-out."""

import itertools
from datetime import timedelta
from unittest.mock import patch

import django.test
import pytest
from django.utils import timezone

from teatree.core import agent_admission
from teatree.core.admission import measured_runtime
from teatree.core.admission.measured_admission import Decision
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.models.external_delivery import mark_external_delivery
from teatree.loop.phases.orchestrate import _dispatchable_filter, orchestrate_phase
from tests._expedite_kit import due_today

_url_counter = itertools.count()


@pytest.fixture(autouse=True)
def measured_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(measured_runtime, "recorded_count", lambda: 3)
    monkeypatch.setattr(
        agent_admission, "read_capacity", lambda _running: Decision(3, "headroom", 3, hold=False, inputs={})
    )


def _dispatchable_task(*, phase: str = "coding", role: str = Ticket.Role.AUTHOR) -> Task:
    n = next(_url_counter)
    ticket = Ticket.objects.create(extra=due_today(), role=role, issue_url=f"https://x/{phase}/{n}", overlay="acme")
    session = Session.objects.create(ticket=ticket, agent_id=f"a-{ticket.pk}")
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.PENDING)


def _claim_task(task: Task) -> Task:
    """Mark a dispatchable task as CLAIMED with a live lease, simulating an in-flight worker."""
    now = timezone.now()
    task.status = Task.Status.CLAIMED
    task.claimed_by = "test-worker"
    task.claimed_at = now
    task.heartbeat_at = now
    task.lease_expires_at = now + timedelta(seconds=300)
    task.save(update_fields=["status", "claimed_by", "claimed_at", "heartbeat_at", "lease_expires_at"])
    return task


class TestOrchestratePhaseMeasuredCount(django.test.TestCase):
    """The manifest admits at most the measured count of three seats, whatever the backlog size."""

    def test_backlog_table(self) -> None:
        for backlog, expected in [(0, 0), (2, 2), (3, 3), (5, 3)]:
            with self.subTest(backlog=backlog):
                Task.objects.all().delete()
                for _ in range(backlog):
                    _dispatchable_task()
                manifest = orchestrate_phase(claim=True)
                assert manifest.cap == expected
                assert len(manifest.entries) == expected
                assert Task.objects.filter(status=Task.Status.CLAIMED).count() == expected


class TestOrchestratePhaseClaimSemantics(django.test.TestCase):
    def test_many_live_pull_requests_do_not_hold_starters(self) -> None:
        for index in range(20):
            ticket = Ticket.objects.create()
            PullRequest.objects.record_opened(
                ticket=ticket, url=f"https://github.com/example-org/example-repo/pull/{index + 300}"
            )
        starters = [_dispatchable_task(phase="coding") for _ in range(2)]

        manifest = orchestrate_phase(claim=True)

        assert [entry.task_id for entry in manifest.entries] == [row.pk for row in starters]
        assert Task.objects.get(pk=starters[0].pk).status == Task.Status.CLAIMED
        assert Task.objects.get(pk=starters[1].pk).status == Task.Status.CLAIMED

    def test_default_plan_is_read_only_and_claims_nothing(self) -> None:
        task = _dispatchable_task()
        manifest = orchestrate_phase()
        assert [e.task_id for e in manifest.entries] == [task.pk]
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_claim_uses_the_existing_cas_and_marks_rows_claimed(self) -> None:
        task = _dispatchable_task()
        orchestrate_phase(claim=True, claimed_by="orchestrate-x")
        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "orchestrate-x"

    def test_non_dispatchable_rows_are_left_untouched(self) -> None:
        # A reviewer-role coding task has no registered subagent, so it is
        # not dispatchable and must never be admitted.
        ticket = Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url="https://x/n", overlay="acme")
        session = Session.objects.create(ticket=ticket, agent_id="n")
        orphan = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.PENDING)
        manifest = orchestrate_phase(claim=True)
        assert manifest.entries == []
        orphan.refresh_from_db()
        assert orphan.status == Task.Status.PENDING

    def test_manifest_entry_carries_subagent_and_issue_url(self) -> None:
        task = _dispatchable_task(phase="coding")
        manifest = orchestrate_phase(claim=True)
        entry = manifest.entries[0]
        assert entry.task_id == task.pk
        assert entry.subagent == "t3:coder"
        assert entry.issue_url == task.ticket.issue_url
        assert entry.overlay == "acme"


class TestOrchestratePhaseMergeOrder(django.test.TestCase):
    def test_merge_order_puts_tasks_nearer_shipping_first(self) -> None:
        coding = _dispatchable_task(phase="coding")
        shipping = _dispatchable_task(phase="shipping")
        testing = _dispatchable_task(phase="testing")
        manifest = orchestrate_phase(claim=True)
        assert manifest.merge_order == [shipping.pk, testing.pk, coding.pk]


class TestOrchestratePhaseFailOpen(django.test.TestCase):
    def test_a_single_dispatchable_task_is_admitted(self) -> None:
        _dispatchable_task()
        manifest = orchestrate_phase(claim=True)
        assert manifest.cap == 1
        assert len(manifest.entries) == 1

    def test_claim_sweep_db_error_degrades_to_partial_manifest(self) -> None:
        _dispatchable_task()
        with patch("teatree.core.models.task.Task.objects.claim_next_pending", side_effect=RuntimeError("db down")):
            manifest = orchestrate_phase(claim=True)
        assert manifest.entries == []


class TestPipelinedWIPStandingCap(django.test.TestCase):
    """Pipelined WIP cap: admitted + in-flight claimed <= cap at all times."""

    def test_in_flight_claimed_tasks_reduce_available_budget(self) -> None:
        already_claimed = _claim_task(_dispatchable_task())
        pending = _dispatchable_task()
        manifest = orchestrate_phase(claim=False)
        assert manifest.cap == 1
        assert len(manifest.entries) == 1
        assert manifest.entries[0].task_id == pending.pk
        already_claimed.refresh_from_db()
        assert already_claimed.status == Task.Status.CLAIMED

    def test_cap_is_never_exceeded_when_all_slots_already_claimed(self) -> None:
        for _ in range(3):
            _claim_task(_dispatchable_task())
        for _ in range(2):
            _dispatchable_task()
        manifest = orchestrate_phase(claim=True)
        assert manifest.cap == 0
        assert manifest.entries == []
        assert Task.objects.filter(status=Task.Status.CLAIMED).count() == 3

    def test_expired_lease_tasks_are_not_counted_as_in_flight(self) -> None:
        stale = _dispatchable_task()
        stale.status = Task.Status.CLAIMED
        stale.claimed_by = "dead-worker"
        stale.claimed_at = timezone.now() - timedelta(seconds=600)
        stale.lease_expires_at = timezone.now() - timedelta(seconds=300)
        stale.save(update_fields=["status", "claimed_by", "claimed_at", "lease_expires_at"])
        _claim_task(_dispatchable_task())  # live lease — must be subtracted
        pending = _dispatchable_task()
        manifest = orchestrate_phase(claim=False)
        # live-lease task reduces budget by 1; expired-lease task does not
        assert manifest.cap == 1
        assert len(manifest.entries) == 1
        assert manifest.entries[0].task_id == pending.pk

    def test_non_dispatchable_claimed_tasks_are_not_counted(self) -> None:
        non_dispatchable = _claim_task(_dispatchable_task(role=Ticket.Role.REVIEWER, phase="coding"))
        _claim_task(_dispatchable_task())  # dispatchable claimed — must be subtracted
        pending = _dispatchable_task()
        manifest = orchestrate_phase(claim=False)
        # only the dispatchable claimed task reduces the budget
        assert manifest.cap == 1
        assert len(manifest.entries) == 1
        assert manifest.entries[0].task_id == pending.pk
        non_dispatchable.refresh_from_db()
        assert non_dispatchable.status == Task.Status.CLAIMED

    def test_admitted_plus_in_flight_never_exceeds_cap(self) -> None:
        _claim_task(_dispatchable_task())
        for _ in range(3):
            _dispatchable_task()
        manifest = orchestrate_phase(claim=True)
        admitted = len(manifest.entries)
        in_flight_before = 1
        assert admitted + in_flight_before <= 3


class TestAdmissionPriority(django.test.TestCase):
    """A queued TODO/followup admits before a new-ticket auto-start."""

    def _new_ticket_planning_task(self) -> Task:
        return _dispatchable_task(phase="planning")

    def _followup_task(self, phase: str = "planning") -> Task:
        # A followup carries a parent_task, so it is continuing work — never a
        # brand-new-ticket auto-start even on an initial phase.
        parent = _dispatchable_task(phase=phase)
        n = next(_url_counter)
        ticket = Ticket.objects.create(
            extra=due_today(), role=Ticket.Role.AUTHOR, issue_url=f"https://x/fu/{n}", overlay="acme"
        )
        session = Session.objects.create(ticket=ticket, agent_id=f"fu-{ticket.pk}")
        return Task.objects.create(
            ticket=ticket, session=session, phase=phase, status=Task.Status.PENDING, parent_task=parent
        )

    def test_downstream_phase_admits_before_lower_pk_new_ticket(self) -> None:
        # The coding task is created FIRST (lower pk) but is TODO work; the
        # planning task auto-starts a new ticket → coding admits first.
        new_ticket = self._new_ticket_planning_task()
        todo = _dispatchable_task(phase="coding")
        assert todo.pk > new_ticket.pk  # FIFO alone would put the new ticket first
        manifest = orchestrate_phase(claim=True)
        assert [e.task_id for e in manifest.entries] == [todo.pk, new_ticket.pk]
        todo.refresh_from_db()
        assert todo.status == Task.Status.CLAIMED

    def test_followup_planning_admits_before_new_ticket_planning(self) -> None:
        # Two planning tasks; the followup (parent_task set) is continuing work
        # and must drain before the un-parented new-ticket planning task, even
        # though the new ticket has the lower pk.
        new_ticket = self._new_ticket_planning_task()
        followup = self._followup_task(phase="planning")
        assert followup.pk > new_ticket.pk
        manifest = orchestrate_phase(claim=False)
        assert manifest.entries[0].task_id == followup.pk

    def test_two_new_tickets_keep_fifo_order_within_the_band(self) -> None:
        first = self._new_ticket_planning_task()
        second = self._new_ticket_planning_task()
        manifest = orchestrate_phase(claim=False)
        assert [e.task_id for e in manifest.entries] == [first.pk, second.pk]

    def test_planner_serves_the_oldest_started_pull_request(self) -> None:
        newer = _dispatchable_task(phase="coding")
        older = _dispatchable_task(phase="coding")
        PullRequest.objects.record_opened(
            ticket=newer.ticket, url="https://github.com/example-org/example-repo/pull/804"
        )
        PullRequest.objects.record_opened(
            ticket=older.ticket, url="https://github.com/example-org/example-repo/pull/805"
        )
        Task.objects.filter(pk=older.pk).update(admitted_at=timezone.now() - timedelta(days=3))
        Task.objects.filter(pk=newer.pk).update(admitted_at=timezone.now() - timedelta(days=1))

        manifest = orchestrate_phase(claim=False)

        assert [entry.task_id for entry in manifest.entries] == [older.pk, newer.pk]


class TestBughuntDispatchable(django.test.TestCase):
    """The registered bughunt phase is admittable by the orchestrate planner."""

    def test_bughunt_task_is_admitted_and_carries_its_subagent(self) -> None:
        task = _dispatchable_task(phase="bughunt")
        manifest = orchestrate_phase(claim=True)
        assert [e.task_id for e in manifest.entries] == [task.pk]
        assert manifest.entries[0].subagent == "t3:bughunter"


class TestDispatchExcludesLiveExternalDelivery(django.test.TestCase):
    """A unit under a live delivery lease must never be dispatched.

    Reproduces the double-dispatch incident: a hand-delivery owner advanced a
    ticket WORK_STARTED -> PLAN_RECORDED with the lease still live, the loop scheduled a
    ``coding`` Task, and the dispatch chokepoint admitted it -> two coders on
    one ticket. The chokepoint must exclude any phase on a hand-delivered ticket.
    """

    def _lease(self, ticket: Ticket, *, lease_seconds: int) -> None:
        mark_external_delivery(ticket, lease_seconds=lease_seconds)
        ticket.refresh_from_db()

    def test_live_lease_coding_task_is_excluded_from_dispatchable_filter(self) -> None:
        task = _dispatchable_task(phase="coding")
        self._lease(task.ticket, lease_seconds=3600)
        dispatchable = Task.objects.filter(status=Task.Status.PENDING).filter(_dispatchable_filter())
        assert task.pk not in set(dispatchable.values_list("pk", flat=True))

    def test_live_lease_coding_task_is_not_claimed(self) -> None:
        task = _dispatchable_task(phase="coding")
        self._lease(task.ticket, lease_seconds=3600)
        claimed = Task.objects.claim_next_pending(claimed_by="loop", extra_filter=_dispatchable_filter())
        assert claimed is None
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_live_lease_task_is_not_admitted_by_orchestrate(self) -> None:
        task = _dispatchable_task(phase="coding")
        self._lease(task.ticket, lease_seconds=3600)
        manifest = orchestrate_phase(claim=True)
        assert manifest.entries == []
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_expired_lease_coding_task_dispatches(self) -> None:
        task = _dispatchable_task(phase="coding")
        self._lease(task.ticket, lease_seconds=-1)
        claimed = Task.objects.claim_next_pending(claimed_by="loop", extra_filter=_dispatchable_filter())
        assert claimed is not None
        assert claimed.pk == task.pk

    def test_absent_lease_coding_task_dispatches(self) -> None:
        task = _dispatchable_task(phase="coding")
        claimed = Task.objects.claim_next_pending(claimed_by="loop", extra_filter=_dispatchable_filter())
        assert claimed is not None
        assert claimed.pk == task.pk

    def test_malformed_lease_coding_task_dispatches(self) -> None:
        task = _dispatchable_task(phase="coding")
        task.ticket.extra = {"external_delivery": {"expires_at": "not-a-date"}}
        task.ticket.save(update_fields=["extra"])
        claimed = Task.objects.claim_next_pending(claimed_by="loop", extra_filter=_dispatchable_filter())
        assert claimed is not None
        assert claimed.pk == task.pk

    def test_terminal_ticket_with_live_lease_still_excluded(self) -> None:
        # A terminal ticket carrying a live lease is still excluded — the
        # exclusion is by lease liveness, not by FSM state. Such a task is not
        # normally dispatched anyway, so excluding it is conservative and safe.
        task = _dispatchable_task(phase="coding")
        task.ticket.state = Ticket.State.MERGED
        task.ticket.save(update_fields=["state"])
        self._lease(task.ticket, lease_seconds=3600)
        dispatchable = Task.objects.filter(status=Task.Status.PENDING).filter(_dispatchable_filter())
        assert task.pk not in set(dispatchable.values_list("pk", flat=True))
