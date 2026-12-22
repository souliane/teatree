"""Repair-loop robustness: per-phase iteration budget + stall detection.

Two gaps vs the verify→diagnose→patch→re-verify repair-loop design closed here:
a visible per-ticket/per-phase iteration counter with a configurable cap
(``MaxIterationsExceeded``), and an error-fingerprint stall detector
(``IterationStalled``) that escalates to the user via a ``DeferredQuestion``
instead of burning another attempt re-running the identical failure.
"""

import pytest
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.agents.envelope_refusal import NO_ENVELOPE_ERROR
from teatree.core.factory.halted_retries import halted_retry_signals
from teatree.core.modelkit.task_failure_taxonomy import (
    CANCELLED_PREFIX,
    LEASE_EXPIRED_PREFIX,
    PLAN_STALE_PREFIX,
    SUPERSEDED_PREFIX,
)
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.usage_window_state import LIMIT_PARKED_PREFIX
from teatree.core.repair_loop import (
    MAX_REOFFERS,
    IterationStalled,
    MaxIterationsExceeded,
    is_kind_stalled,
    max_phase_iterations,
    requeue_verdict,
    terminal_reason_fingerprint,
)
from teatree.loop.transient_requeue import requeue_transient_failed


def _failed_attempt(task: Task, *, error: str) -> TaskAttempt:
    return TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=1,
        error=error,
    )


def _park_attempt(task: Task) -> TaskAttempt:
    return TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=1,
        error=f"{LIMIT_PARKED_PREFIX}session window active",
    )


class TestIterationCounter(TestCase):
    def _phase_task(self, ticket: Ticket, *, phase: str) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        return Task.objects.create(ticket=ticket, session=session, phase=phase)

    def test_iteration_increments_per_attempt_of_same_phase(self) -> None:
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket, phase="coding")
        first = _failed_attempt(task, error="boom-1")
        second = _failed_attempt(task, error="boom-2")
        assert first.iteration == 1
        assert second.iteration == 2

    def test_iteration_is_per_phase_not_global(self) -> None:
        ticket = Ticket.objects.create()
        coding = self._phase_task(ticket, phase="coding")
        testing = self._phase_task(ticket, phase="testing")
        _failed_attempt(coding, error="c1")
        first_testing = _failed_attempt(testing, error="t1")
        # A different phase starts its own iteration sequence at 1.
        assert first_testing.iteration == 1

    def test_iteration_counts_across_requeued_tasks_of_same_phase(self) -> None:
        # A re-queue creates a NEW Task row for the same (ticket, phase); the
        # iteration counter must span those rows, not reset per Task.
        ticket = Ticket.objects.create()
        first_task = self._phase_task(ticket, phase="coding")
        _failed_attempt(first_task, error="c1")
        Task.objects.filter(pk=first_task.pk).update(status=Task.Status.FAILED)
        requeued = self._phase_task(ticket, phase="coding")
        requeued_attempt = _failed_attempt(requeued, error="c2")
        assert requeued_attempt.iteration == 2
        assert requeued.phase_iteration_count() == 2

    def test_short_verb_and_gerund_count_as_same_phase(self) -> None:
        ticket = Ticket.objects.create()
        review = self._phase_task(ticket, phase="review")
        _failed_attempt(review, error="r1")
        Task.objects.filter(pk=review.pk).update(status=Task.Status.FAILED)
        reviewing = self._phase_task(ticket, phase="reviewing")
        second = _failed_attempt(reviewing, error="r2")
        assert second.iteration == 2

    def test_park_rows_are_not_stamped_and_do_not_advance_real_iteration(self) -> None:
        # A limit_parked attempt is a scheduling event, not a work iteration.
        # The budget query (task_repair_queries.phase_attempts) already EXCLUDES park rows, so
        # the stamp must too — otherwise park rows carry bogus work-iteration numbers
        # (observed max 281 vs a cap of 5) that corrupt "attempt N/max" and the S5
        # signal. Real attempts count only real attempts; parks stay at the 0 sentinel.
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket, phase="coding")
        first = _failed_attempt(task, error="boom-1")
        park1 = _park_attempt(task)
        second = _failed_attempt(task, error="boom-2")
        park2 = _park_attempt(task)
        third = _failed_attempt(task, error="boom-3")
        assert [first.iteration, second.iteration, third.iteration] == [1, 2, 3]
        assert park1.iteration == 0
        assert park2.iteration == 0

    def test_non_work_rows_are_stamped_zero_and_do_not_advance_real_iteration(self) -> None:
        task = self._phase_task(Ticket.objects.create(), phase="coding")
        non_work_errors = (
            f"{CANCELLED_PREFIX}operator",
            f"{PLAN_STALE_PREFIX}base moved",
            f"{SUPERSEDED_PREFIX}rework",
            f"{LEASE_EXPIRED_PREFIX}lease held by worker expired",
            "subscription_session: window used",
        )

        stamps = [_failed_attempt(task, error=error).iteration for error in non_work_errors]

        assert stamps == [0] * len(non_work_errors)
        assert _failed_attempt(task, error="boom").iteration == 1
        assert task.phase_iteration_count() == 1


class TestTerminalReasonFingerprint(TestCase):
    def test_identical_reasons_hash_identically(self) -> None:
        assert terminal_reason_fingerprint("the same failure") == terminal_reason_fingerprint("the same failure")

    def test_distinct_reasons_hash_differently(self) -> None:
        assert terminal_reason_fingerprint("failure A") != terminal_reason_fingerprint("failure B")

    def test_transient_noise_does_not_defeat_identity(self) -> None:
        # Timestamps / pids / hex ids / tmp paths are transient noise; two
        # otherwise-identical reasons must fingerprint the same so the stall
        # check sees them as "identical".
        a = "[2026-06-24 04:10:23] worker pid=12345 failed at /tmp/abc123/run: lookup error 0xdeadbeef"
        b = "[2026-06-23 19:02:01] worker pid=98765 failed at /tmp/zzz999/run: lookup error 0xfeedface"
        assert terminal_reason_fingerprint(a) == terminal_reason_fingerprint(b)

    def test_empty_reason_has_no_fingerprint(self) -> None:
        assert terminal_reason_fingerprint("") == ""
        assert terminal_reason_fingerprint("   ") == ""


class TestAttemptStampsFingerprint(TestCase):
    def test_failed_attempt_stamps_fingerprint(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        attempt = _failed_attempt(task, error="some failure")
        assert attempt.error_fingerprint == terminal_reason_fingerprint("some failure")

    def test_clean_attempt_has_empty_fingerprint(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        attempt = TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now(),
            exit_code=0,
        )
        assert attempt.error_fingerprint == ""


class TestMaxPhaseIterationsConfig(TestCase):
    def test_default_is_a_sensible_positive_cap(self) -> None:
        assert max_phase_iterations() >= 1

    @override_settings(MAX_PHASE_ITERATIONS=2)
    def test_setting_overrides_default(self) -> None:
        assert max_phase_iterations() == 2


@override_settings(MAX_PHASE_ITERATIONS=3)
class TestCheckRequeueAllowed(TestCase):
    def _phase_task(self, ticket: Ticket, *, phase: str = "coding") -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        return Task.objects.create(ticket=ticket, session=session, phase=phase)

    def test_under_cap_with_distinct_failures_is_allowed(self) -> None:
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        _failed_attempt(task, error="failure A")
        # One attempt so far, distinct failures only — re-queue is fine.
        task.check_requeue_allowed()  # must not raise

    def test_non_repair_kinds_do_not_spend_the_budget(self) -> None:
        task = self._phase_task(Ticket.objects.create())
        for error in (f"{CANCELLED_PREFIX}operator", f"{PLAN_STALE_PREFIX}base", f"{SUPERSEDED_PREFIX}rework"):
            _failed_attempt(task, error=error)

        assert task.phase_iteration_count() == 0
        task.check_requeue_allowed()

    def test_superseded_route_hop_does_not_spend_the_budget(self) -> None:
        task = self._phase_task(Ticket.objects.create())
        source = _failed_attempt(task, error="harness_refused: no executable")
        successor = TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now(),
            exit_code=0,
            fallback_from_attempt=source,
        )

        assert task.phase_iteration_count() == 1
        assert successor.iteration == 1
        task.check_requeue_allowed()

    def test_route_refusal_without_successor_still_spends_the_budget(self) -> None:
        task = self._phase_task(Ticket.objects.create())
        _failed_attempt(task, error="harness_refused: no executable")

        assert task.phase_iteration_count() == 1

    def test_a_park_successor_does_not_supersede_work(self) -> None:
        task = self._phase_task(Ticket.objects.create())
        source = _failed_attempt(task, error="route refusal")
        park = TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now(),
            exit_code=1,
            error=f"{LIMIT_PARKED_PREFIX}window active",
            fallback_from_attempt=source,
        )

        assert park.iteration == 0
        assert task.phase_iteration_count() == 1

    def test_embedded_cancel_text_remains_a_work_failure(self) -> None:
        task = self._phase_task(Ticket.objects.create())
        failure = _failed_attempt(task, error="result_error: connection dropped, request cancelled: client gone")

        assert failure.iteration == 1
        assert task.phase_iteration_count() == 1

    def test_consecutive_lease_reaps_do_not_stall_a_phase(self) -> None:
        task = self._phase_task(Ticket.objects.create())
        for _ in range(2):
            _failed_attempt(task, error=f"{LEASE_EXPIRED_PREFIX}lease held by worker expired")

        assert task.phase_iteration_count() == 0
        task.check_requeue_allowed()

    @override_settings(MAX_PHASE_ITERATIONS=5)
    def test_five_non_work_rows_leave_the_cap_available(self) -> None:
        cancelled = self._phase_task(Ticket.objects.create())
        lease_reaped = self._phase_task(Ticket.objects.create())
        route = self._phase_task(Ticket.objects.create())
        for index in range(5):
            _failed_attempt(cancelled, error=f"{CANCELLED_PREFIX}operator {index}")
            _failed_attempt(lease_reaped, error=f"{LEASE_EXPIRED_PREFIX}worker {index}")
        previous = None
        for index in range(5):
            previous = TaskAttempt.objects.create(
                task=route,
                ended_at=timezone.now(),
                exit_code=1,
                error=f"route refusal {index}",
                fallback_from_attempt=previous,
            )
        TaskAttempt.objects.create(
            task=route,
            ended_at=timezone.now(),
            exit_code=0,
            fallback_from_attempt=previous,
        )

        for task, expected in ((cancelled, 0), (lease_reaped, 0), (route, 1)):
            assert task.phase_iteration_count() == expected
            task.check_requeue_allowed()

    @override_settings(MAX_PHASE_ITERATIONS=5)
    def test_five_genuine_failures_exhaust_the_cap(self) -> None:
        task = self._phase_task(Ticket.objects.create())
        for error in ("alpha", "bravo", "charlie", "delta", "echo"):
            _failed_attempt(task, error=error)

        with pytest.raises(MaxIterationsExceeded):
            task.check_requeue_allowed()

    def test_at_cap_raises_max_iterations_exceeded(self) -> None:
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        _failed_attempt(task, error="A")
        _failed_attempt(task, error="B")
        _failed_attempt(task, error="C")
        with pytest.raises(MaxIterationsExceeded):
            task.check_requeue_allowed()

    def test_distinct_fingerprints_do_not_trip_stall_below_cap(self) -> None:
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        _failed_attempt(task, error="failure A")
        _failed_attempt(task, error="failure B")
        # 2 attempts < cap 3, distinct fingerprints → keep retrying, no raise.
        task.check_requeue_allowed()

    def test_two_identical_fingerprints_raise_iteration_stalled(self) -> None:
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        _failed_attempt(task, error="the identical failure")
        _failed_attempt(task, error="the identical failure")
        with pytest.raises(IterationStalled):
            task.check_requeue_allowed()

    def test_cancel_between_identical_failures_breaks_stall_adjacency(self) -> None:
        task = self._phase_task(Ticket.objects.create())
        _failed_attempt(task, error="same defect")
        _failed_attempt(task, error=f"{CANCELLED_PREFIX}operator paused retry")
        _failed_attempt(task, error="same defect")

        task.check_requeue_allowed()

    def test_stall_raises_without_a_question(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/1")
        task = self._phase_task(ticket)
        _failed_attempt(task, error="the identical failure")
        _failed_attempt(task, error="the identical failure")
        with pytest.raises(IterationStalled):
            task.check_requeue_allowed()
        assert not DeferredQuestion.objects.exists()

    def test_stall_leaves_the_task_unchanged(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/9")
        task = self._phase_task(ticket)
        _failed_attempt(task, error="the identical failure")
        _failed_attempt(task, error="the identical failure")
        with pytest.raises(IterationStalled):
            task.check_requeue_allowed()
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert not DeferredQuestion.objects.exists()

    def test_repeated_stall_verdicts_remain_question_free(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/7")
        task = self._phase_task(ticket)
        _failed_attempt(task, error="the identical failure")
        _failed_attempt(task, error="the identical failure")
        for _ in range(2):
            with pytest.raises(IterationStalled):
                task.check_requeue_allowed()
        assert not DeferredQuestion.objects.exists()

    def test_non_consecutive_identical_does_not_stall(self) -> None:
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        _failed_attempt(task, error="same")
        _failed_attempt(task, error="different")
        # last two are (different, same)-ordered → not two-consecutive-identical.
        task.check_requeue_allowed()

    def test_two_causeless_failures_do_not_stall(self) -> None:
        # ``no_result_envelope`` is a CONSTANT string, so two of them always
        # fingerprint-match — the phase would halt on "we learned nothing, twice".
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        _failed_attempt(task, error=NO_ENVELOPE_ERROR)
        _failed_attempt(task, error=NO_ENVELOPE_ERROR)
        task.check_requeue_allowed()  # must not raise
        assert DeferredQuestion.pending().count() == 0

    def test_two_runtime_ceilings_do_not_stall(self) -> None:
        # The sibling causeless kind: a run cut off at its ceiling reported nothing
        # about why the work is unfinished, so two of them are one silence repeated.
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        _failed_attempt(task, error="stuck_loop: runtime ceiling exceeded after 3600s")
        _failed_attempt(task, error="stuck_loop: runtime ceiling exceeded after 3600s")
        task.check_requeue_allowed()  # must not raise

    def test_causeless_failures_still_burn_the_iteration_budget(self) -> None:
        # The drop is from the stall COMPARISON only: the attempts still count, so a
        # phase that keeps reporting nothing still escalates at the cap (3 here).
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        for _ in range(3):
            _failed_attempt(task, error=NO_ENVELOPE_ERROR)
        with pytest.raises(MaxIterationsExceeded):
            task.check_requeue_allowed()

    def test_a_causeless_failure_never_masks_an_adjacent_named_stall(self) -> None:
        # Control on the other side: dropping the causeless attempt must not shorten the
        # window so far that two identical NAMED defects stop stalling.
        ticket = Ticket.objects.create()
        task = self._phase_task(ticket)
        _failed_attempt(task, error="missing required evidence for phase 'coding'")
        _failed_attempt(task, error="missing required evidence for phase 'coding'")
        with pytest.raises(IterationStalled):
            task.check_requeue_allowed()

    def test_synthetic_cadence_ticket_is_exempt_from_the_iteration_cap(self) -> None:
        # A PhaseCadence-anchored ticket (architectural_review, docs_refresh, …) recurs
        # forever by design — the scanner re-fires it every cadence_hours /
        # after_merge_count for the overlay's whole lifetime, so a LIFETIME attempt
        # count is not a doom signal the way it is for a one-shot deliverable ticket.
        ticket = Ticket.objects.create(issue_url="architectural-review://t3-teatree")
        task = self._phase_task(ticket, phase="architectural_review")
        _failed_attempt(task, error="A")
        _failed_attempt(task, error="B")
        _failed_attempt(task, error="C")
        task.check_requeue_allowed()  # must not raise, even at/over the cap

    def test_synthetic_cadence_ticket_still_stalls_on_identical_failures(self) -> None:
        # The cap exemption must not swallow stall detection: two consecutive
        # identical failures are still a real, actionable signal on a cadence phase.
        ticket = Ticket.objects.create(issue_url="architectural-review://t3-teatree")
        task = self._phase_task(ticket, phase="architectural_review")
        _failed_attempt(task, error="the identical failure")
        _failed_attempt(task, error="the identical failure")
        with pytest.raises(IterationStalled):
            task.check_requeue_allowed()

    def test_a_displaced_claim_still_stalls_on_identical_failures(self) -> None:
        task = self._phase_task(Ticket.objects.create(issue_url="https://example.com/issues/22"))
        _failed_attempt(task, error="the identical failure")
        _failed_attempt(task, error="the identical failure")

        with pytest.raises(IterationStalled):
            task.check_requeue_allowed(displaced=True)


@override_settings(MAX_PHASE_ITERATIONS=3)
class TestReclaimEnforcesRepairLoop(TestCase):
    """The re-queue chokepoint (``reclaim_orphaned_claims``) honours the budget."""

    def _orphaned_phase_task(self, ticket: Ticket, *, phase: str = "coding") -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        past = timezone.now() - timezone.timedelta(seconds=600)
        return Task.objects.create(
            ticket=ticket,
            session=session,
            phase=phase,
            status=Task.Status.CLAIMED,
            claimed_by="worker",
            claimed_at=past,
            lease_expires_at=past,
        )

    def test_distinct_failures_below_cap_are_requeued(self) -> None:
        ticket = Ticket.objects.create()
        task = self._orphaned_phase_task(ticket)
        _failed_attempt(task, error="failure A")
        reclaimed = Task.objects.reclaim_orphaned_claims()
        task.refresh_from_db()
        assert reclaimed == 1
        assert task.status == Task.Status.PENDING

    def test_stalled_phase_is_not_requeued_and_escalates(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/2")
        task = self._orphaned_phase_task(ticket)
        _failed_attempt(task, error="the identical failure")
        _failed_attempt(task, error="the identical failure")
        Task.objects.reclaim_orphaned_claims()
        task.refresh_from_db()
        # NOT returned to PENDING — the stall refused the re-queue.
        assert task.status != Task.Status.PENDING
        assert not DeferredQuestion.objects.exists()
        # No NEW attempt was created by the refused re-queue.
        assert task.attempts.count() == 2

    def test_over_cap_phase_is_not_requeued(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/3")
        task = self._orphaned_phase_task(ticket)
        _failed_attempt(task, error="A")
        _failed_attempt(task, error="B")
        _failed_attempt(task, error="C")
        Task.objects.reclaim_orphaned_claims()
        task.refresh_from_db()
        assert task.status != Task.Status.PENDING

    def test_synthetic_cadence_ticket_over_cap_is_still_requeued(self) -> None:
        ticket = Ticket.objects.create(issue_url="architectural-review://t3-teatree")
        task = self._orphaned_phase_task(ticket, phase="architectural_review")
        _failed_attempt(task, error="A")
        _failed_attempt(task, error="B")
        _failed_attempt(task, error="C")
        reclaimed = Task.objects.reclaim_orphaned_claims()
        task.refresh_from_db()
        assert reclaimed == 1
        assert task.status == Task.Status.PENDING


class TestReofferBudget(TestCase):
    """The bound that survives an attempt ledger nothing ever writes to.

    The iteration cap and the stall detector both read ``TaskAttempt`` rows, so a
    dispatch that returns without recording its outcome leaves both frozen: the same
    unit is reclaimed and re-offered forever behind a completed counter that never
    moves, with nothing counting or signalling it. The re-offer budget is counted on
    the row instead, so it terminates with zero attempts recorded.
    """

    def _orphaned_phase_task(self, ticket: Ticket, *, reclaim_count: int = 0) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        past = timezone.now() - timezone.timedelta(seconds=600)
        return Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
            status=Task.Status.CLAIMED,
            claimed_by="worker",
            claimed_at=past,
            lease_expires_at=past,
            reclaim_count=reclaim_count,
        )

    def test_each_reclaim_counts_the_re_offer(self) -> None:
        task = self._orphaned_phase_task(Ticket.objects.create())

        assert Task.objects.reclaim_orphaned_claims() == 1

        task.refresh_from_db()
        assert task.reclaim_count == 1

    def test_a_never_recorded_unit_stops_being_re_offered_and_signals(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/9")
        task = self._orphaned_phase_task(ticket, reclaim_count=MAX_REOFFERS)

        assert Task.objects.reclaim_orphaned_claims() == 0

        task.refresh_from_db()
        assert task.status != Task.Status.PENDING
        assert not task.attempts.exists()
        assert not DeferredQuestion.objects.exists()
        assert Task.objects.reap_stale_claims() == 1
        assert requeue_transient_failed() == 0
        assert halted_retry_signals().signals

    def test_the_last_re_offer_within_budget_still_happens(self) -> None:
        task = self._orphaned_phase_task(Ticket.objects.create(), reclaim_count=MAX_REOFFERS - 1)

        assert Task.objects.reclaim_orphaned_claims() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert DeferredQuestion.pending().count() == 0

    def test_the_signal_is_recorded_once_per_ticket_phase(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/10")
        self._orphaned_phase_task(ticket, reclaim_count=MAX_REOFFERS)

        Task.objects.reclaim_orphaned_claims()
        Task.objects.reclaim_orphaned_claims()

        assert not DeferredQuestion.objects.exists()


class TestKindStall:
    """The named-cause circuit-breaker: a repeated DETERMINISTIC cause is a stall.

    The fingerprint stall compares free text, so two runs of one deterministic defect
    whose message carries a varying detail never match. The recorded ``FailureKind``
    is the comparable name that closes it.
    """

    def test_two_identical_kinds_are_a_stall(self) -> None:
        assert is_kind_stalled(["evidence_missing", "evidence_missing"]) is True

    def test_distinct_kinds_are_not_a_stall(self) -> None:
        assert is_kind_stalled(["recording_refused", "evidence_missing"]) is False

    def test_a_single_kind_is_not_a_stall(self) -> None:
        assert is_kind_stalled(["evidence_missing"]) is False

    def test_no_kinds_is_not_a_stall(self) -> None:
        assert is_kind_stalled([]) is False


class TestRequeueVerdictKindStall:
    def _verdict(self, kinds: list[str] | None = None) -> None:
        requeue_verdict(
            ticket_id=1,
            phase="reviewing",
            iteration_count=1,
            last_two_fingerprints=["fp-a", "fp-b"],
            last_two_deterministic_kinds=kinds,
        )

    def test_repeated_deterministic_kind_stalls_despite_distinct_fingerprints(self) -> None:
        with pytest.raises(IterationStalled):
            self._verdict(["evidence_missing", "evidence_missing"])

    def test_omitting_the_kinds_preserves_the_fingerprint_only_verdict(self) -> None:
        # The default keeps every existing caller byte-identical.
        self._verdict()

    def test_distinct_deterministic_kinds_do_not_stall(self) -> None:
        self._verdict(["recording_refused", "evidence_missing"])
