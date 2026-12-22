"""Re-dispatch of stuck non-terminal tickets — the drain, hard-bounded.

Two populations are drained by one sweep. A **frozen** ticket has ZERO open tasks,
no open PR, and no recent activity: the FSM reads a work-state but nothing is
scheduled to advance it. A **failing** ticket is not idle at all — its latest
attempt for the implied phase failed and nothing is in flight, so it churns rather
than stops. Both classes cover author AND reviewer roles (the failing population is
dominated by the ``reviewing`` phase, which lives on reviewer tickets), and both run
through the SAME repair budget, recording a factory health signal when
the budget is exhausted — so a stuck ticket is drained or surfaced, never silent.
"""

import json
from contextlib import ExitStack
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.agents.envelope_refusal import NO_ENVELOPE_ERROR
from teatree.agents.runner import HarnessOutcome
from teatree.agents.runner_interruption import _record_stuck_outcome
from teatree.core.backend_protocols import PrOpenState
from teatree.core.factory.operational_health import collect_signals
from teatree.core.intake.fix_first import DEFAULT_STUCK_IDLE_HOURS, stuck_idle_hours
from teatree.core.mode_resolution import set_mode_override
from teatree.core.modelkit.task_failure_taxonomy import (
    CANCELLED_PREFIX,
    LEASE_EXPIRED_PREFIX,
    PLAN_STALE_PREFIX,
    REVIEW_UNRECORDABLE_PREFIX,
    FailureKind,
)
from teatree.core.models import Mode, PlanArtifact, PullRequest, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.task_claim import claim_generation
from teatree.core.models.transition import TicketTransition
from teatree.core.repair_loop import max_phase_iterations
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from teatree.loop import stuck_ticket_redispatch
from teatree.loop.stuck_ticket_redispatch import idle_started_author_tickets, redispatch_stuck_tickets
from teatree.loop.tick_recovery import _reap_stale_task_claims
from teatree.utils.git_run import run_strict
from tests._pr_open_state_stub import pr_open_state
from tests._rearmed_review import delivered_review, fail_review, refused_review_at_pushed_head
from tests.factories import record_test_plan
from tests.teatree_core._self_review_helpers import self_review_result
from tests.teatree_core.conftest import record_maker_review_for_test, record_review_context_for_test
from tests.teatree_core.models._shared import _init_repo_with_branch

_REVIEWED_HEAD = "a1b2c3d4" * 5
_REAL_DEFECT = "the review found a real defect in the diff"
_ALREADY_LANDED = "the push gate refused the branch: its content already landed"


def _stuck_ticket(*, state: str = Ticket.State.WORK_STARTED, idle_hours: int = 48) -> Ticket:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=state)
    if state not in {Ticket.State.NOT_STARTED, Ticket.State.SCOPED, Ticket.State.WORK_STARTED}:
        record_test_plan(ticket)
    transition = TicketTransition.objects.create(ticket=ticket, from_state="scoped", to_state=state)
    TicketTransition.objects.filter(pk=transition.pk).update(
        created_at=timezone.now() - timedelta(hours=idle_hours),
    )
    return ticket


def _finished_task(
    ticket: Ticket,
    *,
    phase: str,
    status: str,
    error: str = "",
    hours_ago: int = 0,
) -> Task:
    """A terminal task of *ticket* carrying one recorded attempt, aged *hours_ago*."""
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    task = Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)
    attempt = TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=1 if error else 0,
        error=error,
    )
    if hours_ago:
        TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - timedelta(hours=hours_ago))
    return task


def _lease_reaps(ticket: Ticket, count: int, *, phase: str = "testing") -> None:
    for index in range(count):
        _finished_task(
            ticket, phase=phase, status=Task.Status.FAILED, error=f"{LEASE_EXPIRED_PREFIX}worker {index} died"
        )


def _assert_halted(ticket: Ticket) -> None:
    ticket.refresh_from_db()
    newest = ticket.tasks.order_by("-pk").first()
    assert ticket.extra["stuck_halt"]["newest_task"] == (newest.pk if newest else 0)
    assert not DeferredQuestion.objects.filter(dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}").exists()
    assert any(
        signal.fingerprint.startswith(f"stuck-halt:{ticket.pk}:")
        for signal in collect_signals().signals
        if signal.kind == "halted_retries"
    )


class TestStuckTicketRedispatch(TestCase):
    def test_stuck_started_ticket_schedules_planning(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.WORK_STARTED)

        scheduled = redispatch_stuck_tickets()

        assert scheduled == 1
        planning = ticket.tasks.filter(phase="planning", status=Task.Status.PENDING)
        assert planning.count() == 1

    def test_a_parked_read_keeps_its_owed_step_until_its_retry(self) -> None:
        ticket = _stuck_ticket()
        until = timezone.now() + timedelta(hours=2)
        ticket.record_wait("retry the issue read", until=until, set_by="started-ticket-sweep")
        assert redispatch_stuck_tickets() == 0
        assert not ticket.tasks.exists()
        with patch.object(timezone, "now", return_value=until):
            assert redispatch_stuck_tickets() == 1

    def test_stuck_planned_ticket_schedules_coding(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.PLAN_RECORDED)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="coding", status=Task.Status.PENDING).count() == 1

    def test_stuck_coded_ticket_schedules_testing(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1

    def test_stuck_tested_ticket_schedules_reviewing(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.TESTED)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1

    def test_stuck_reviewed_ticket_schedules_shipping(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.SELF_REVIEWED)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="shipping", status=Task.Status.PENDING).count() == 1

    def test_held_review_is_idle_but_not_redispatched(self) -> None:
        held = _stuck_ticket(state=Ticket.State.SELF_REVIEWED)
        held.merge_extra(
            set_keys={
                "shipping_hold": {
                    "reason": "no worktree row",
                    "skipped": "no shippable diff",
                    "held_at": timezone.now().isoformat(),
                    "checked_at": "",
                }
            }
        )
        ordinary = _stuck_ticket(state=Ticket.State.SELF_REVIEWED)

        assert held in idle_started_author_tickets(now=timezone.now(), threshold_hours=6)
        assert redispatch_stuck_tickets() == 1
        assert not held.tasks.filter(phase="shipping").exists()
        assert not DeferredQuestion.objects.filter(dedupe_marker=f"stuck-redispatch-halt:{held.pk}").exists()
        assert ordinary.tasks.filter(phase="shipping", status=Task.Status.PENDING).count() == 1

    def test_ticket_with_no_activity_record_is_left_alone(self) -> None:
        # No transition and no task means idleness cannot be measured; the sweep
        # must not re-dispatch a ticket it cannot prove is stale.
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.count() == 0

    def test_scheduling_refusal_is_escalated(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.WORK_STARTED)

        with patch.object(Ticket, "schedule_planning", side_effect=InvalidTransitionError("gate refused")):
            scheduled = redispatch_stuck_tickets()

        assert scheduled == 0
        _assert_halted(ticket)

    def test_poison_ticket_does_not_abort_the_sweep(self) -> None:
        # One stuck ticket whose per-item processing raises an unexpected
        # exception must NOT abort the sweep and strand every OTHER stuck ticket. The
        # poison ticket is skipped (logged, left as-is), the healthy one still schedules.
        poison = _stuck_ticket(state=Ticket.State.WORK_STARTED)  # created first ⇒ processed first
        healthy = _stuck_ticket(state=Ticket.State.WORK_STARTED)

        def _raise_on_poison(ticket: Ticket, *, phase: str) -> str | None:
            if ticket.pk == poison.pk:
                msg = "budget query blew up on the poison ticket"
                raise ValueError(msg)
            return None

        with patch(
            "teatree.loop.stuck_ticket_redispatch._budget_halt_reason",
            side_effect=_raise_on_poison,
        ):
            scheduled = redispatch_stuck_tickets()

        assert scheduled == 1  # the healthy ticket was scheduled despite the poison one
        assert healthy.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 1
        assert poison.tasks.count() == 0  # the poison ticket is skipped, never fatal

    def test_bad_idle_threshold_setting_falls_back_to_default(self) -> None:
        with override_settings(STUCK_TICKET_IDLE_HOURS="not-a-number"):
            assert stuck_idle_hours() == DEFAULT_STUCK_IDLE_HOURS

    def test_ticket_with_an_open_task_is_left_alone(self) -> None:
        ticket = _stuck_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.PENDING)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(phase="planning").count() == 1

    def test_recently_active_ticket_is_left_alone(self) -> None:
        ticket = _stuck_ticket(idle_hours=0)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.count() == 0

    def test_terminal_ticket_is_left_alone(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.MERGED)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.count() == 0

    def test_ticket_with_an_open_pr_is_left_alone(self) -> None:
        ticket = _stuck_ticket()
        ticket.pull_requests.create(url="https://ex.com/pr/1", repo="acme/app", iid="1")

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.count() == 0

    def test_budget_exhausted_ticket_is_escalated_not_scheduled(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.WORK_STARTED)
        cap = max_phase_iterations()
        # A run of prior distinct planning-phase failures burns the repair budget.
        for i in range(cap):
            session = Session.objects.create(ticket=ticket, agent_id="planning")
            task = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.FAILED)
            attempt = TaskAttempt.objects.create(
                task=task,
                ended_at=timezone.now(),
                exit_code=1,
                error=f"planning failed run {'x' * (i + 1)}",
            )
            # The failures are stale — the ticket has been sitting since they ran.
            TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - timedelta(hours=48))

        scheduled = redispatch_stuck_tickets()

        assert scheduled == 0
        assert ticket.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 0
        _assert_halted(ticket)
        # Idempotent: a second sweep neither schedules nor spams another escalation.
        assert redispatch_stuck_tickets() == 0
        _assert_halted(ticket)

    def test_repeated_lease_reaps_halt_redispatch_without_spending_repair_iterations(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED)
        for index in range(max_phase_iterations()):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error=f"lease_expired: worker {index} died",
            )

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 0
        _assert_halted(ticket)

    def test_lease_reaps_below_the_cap_remain_retryable(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED)
        for index in range(max_phase_iterations() - 1):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error=f"lease_expired: worker {index} died",
            )

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert not DeferredQuestion.objects.exists()
        assert redispatch_stuck_tickets() == 0
        assert not DeferredQuestion.objects.exists()

    def test_lease_reaps_before_a_work_attempt_do_not_count_towards_the_halt_after_it(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED)
        cap = max_phase_iterations()
        _lease_reaps(ticket, cap)
        _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error=_REAL_DEFECT)
        _lease_reaps(ticket, cap - 1)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert not DeferredQuestion.objects.exists()

    def test_lease_reaps_after_a_work_attempt_count_towards_the_halt(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED)
        _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error=_REAL_DEFECT)
        _lease_reaps(ticket, max_phase_iterations())

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 0
        _assert_halted(ticket)

    def test_an_audit_row_between_two_deterministic_failures_breaks_stall_adjacency(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for error in (
            "missing required evidence for phase 'testing': no tests_run in alpha",
            f"{CANCELLED_PREFIX}operator paused retry",
            "missing required evidence for phase 'testing': no tests_run in beta",
        ):
            _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error=error)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert not DeferredQuestion.objects.exists()

    def test_a_capacity_dip_after_a_clean_attempt_is_not_a_failing_phase(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        _finished_task(ticket, phase="testing", status=Task.Status.COMPLETED)
        dip = LimitMatch(phrase="5-hour limit", cause=LimitCause.SUBSCRIPTION_SESSION).as_reason()
        _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error=dip)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_repeated_exhaustion_failures_do_not_halt_redispatch(self) -> None:
        # A stuck ticket whose recent phase attempts all died on the session limit must
        # NOT be treated as a stalled/doomed phase: usage-limit failures are capacity
        # dips, not defects, so they must not burn the repair budget nor trip the
        # identical-failure stall. The ticket is re-dispatched, never escalated.
        ticket = _stuck_ticket(state=Ticket.State.WORK_STARTED)
        err = LimitMatch(phrase="5-hour limit", cause=LimitCause.SUBSCRIPTION_SESSION).as_reason()
        for _ in range(2):
            session = Session.objects.create(ticket=ticket, agent_id="planning")
            task = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.FAILED)
            attempt = TaskAttempt.objects.create(
                task=task,
                ended_at=timezone.now(),
                exit_code=1,
                error=err,
            )
            TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - timedelta(hours=48))

        scheduled = redispatch_stuck_tickets()

        assert scheduled == 1
        assert ticket.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 1
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def _burn_planning_budget(self, ticket: Ticket) -> None:
        for i in range(max_phase_iterations()):
            session = Session.objects.create(ticket=ticket, agent_id="planning")
            task = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.FAILED)
            attempt = TaskAttempt.objects.create(
                task=task,
                ended_at=timezone.now(),
                exit_code=1,
                error=f"planning failed run {'x' * (i + 1)}",
            )
            TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - timedelta(hours=48))

    def test_halted_ticket_does_not_reprocess_unchanged_inputs(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.WORK_STARTED)
        self._burn_planning_budget(ticket)
        assert redispatch_stuck_tickets() == 0
        _assert_halted(ticket)

        with patch("teatree.loop.stuck_ticket_redispatch._budget_halt_reason") as budget:
            assert redispatch_stuck_tickets() == 0
            budget.assert_not_called()
        _assert_halted(ticket)

    def test_wired_into_tick_recovery(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.WORK_STARTED)

        _reap_stale_task_claims()

        assert ticket.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 1


class TestAStalePlanGetsAPlanningPass(TestCase):
    def _stale(self) -> Ticket:
        ticket = _stuck_ticket(state=Ticket.State.PLAN_RECORDED)
        PlanArtifact.objects.create(ticket=ticket, plan_text="legacy", recorded_by="op")
        _finished_task(
            ticket, phase="coding", status=Task.Status.FAILED, error=f"{PLAN_STALE_PREFIX}stale", hours_ago=1
        )
        return ticket

    def test_the_refusal_mints_a_reaffirm_planning_task_and_its_completion_mints_coding(self) -> None:
        ticket = self._stale()
        Task.objects.filter(ticket=ticket, phase="coding").update(failure_kind=FailureKind.PLAN_STALE)

        assert redispatch_stuck_tickets() == 1

        planning = ticket.tasks.get(phase="planning", status=Task.Status.PENDING)
        assert "The plan is not current" in planning.execution_reason
        assert "per-commit disposition" in planning.execution_reason
        assert not DeferredQuestion.objects.exists()
        _reap_stale_task_claims()
        record_test_plan(ticket)
        Task.objects.filter(pk=planning.pk).update(status=Task.Status.COMPLETED)
        planning.refresh_from_db()
        planning._apply_phase_transition()
        assert ticket.tasks.filter(phase="coding", status=Task.Status.PENDING).count() == 1

    def test_the_tick_queues_exactly_one_planning_pass_with_or_without_an_open_pr(self) -> None:
        tickets: list[tuple[bool, Ticket]] = []
        for open_pr in (False, True):
            ticket = self._stale()
            Task.objects.filter(ticket=ticket, phase="coding").update(failure_kind=FailureKind.PLAN_STALE)
            if open_pr:
                PullRequest.objects.create(
                    ticket=ticket, url=f"https://github.com/o/r/pull/{ticket.pk}", repo="o/r", iid=str(ticket.pk)
                )
            tickets.append((open_pr, ticket))

        _reap_stale_task_claims()

        for open_pr, ticket in tickets:
            with self.subTest(open_pr=open_pr):
                planning = ticket.tasks.get(phase="planning", status=Task.Status.PENDING)
                assert "The plan is not current" in planning.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_a_planning_budget_spent_on_reaffirms_halts_once_internally(self) -> None:
        ticket = self._stale()
        for index in range(max_phase_iterations()):
            _finished_task(ticket, phase="planning", status=Task.Status.FAILED, error=f"no reaffirm {index}")

        assert redispatch_stuck_tickets() == 0

        assert not ticket.tasks.filter(status=Task.Status.PENDING).exists()
        _assert_halted(ticket)


class TestReviewerRoleCandidates(TestCase):
    """Reviewer-role tickets were excluded outright by a ``role=author`` filter."""

    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))

    def _reviewer_ticket(self) -> Ticket:
        # A reviewer ticket is minted at NOT_STARTED and stays there until REVIEW_DELIVERED,
        # so no author state→phase mapping can name its implied phase.
        return Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            issue_url="https://ex.com/org/app/pull/7",
            extra={"reviewed_sha": _REVIEWED_HEAD},
        )

    def _recorded_verdict(self) -> None:
        # No ``ticket=``: the production recorders leave that FK unset, so the sweep has to
        # find the verdict by the PR the reviewer ticket names.
        ReviewVerdict.record(
            pr_id=7,
            slug="org/app",
            reviewed_sha=_REVIEWED_HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer",
        )

    def test_a_lease_lost_review_that_recorded_its_verdict_is_not_redispatched(self) -> None:
        # The duplicate-dispatch half: reviews that had already produced their
        # verdict read as failed, so the sweep queued three concurrent tasks for one PR.
        ticket = self._reviewer_ticket()
        _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error="stuck_loop: lease lost for task 1")
        self._recorded_verdict()

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_the_dispatched_head_is_what_the_sweep_reads(self) -> None:
        # The population the issue's tasks come from: the head is on the dispatch row,
        # and the ticket carries none at all.
        ticket = self._reviewer_ticket()
        ticket.merge_extra(pop_keys=["reviewed_sha"])
        task = _finished_task(
            ticket, phase="reviewing", status=Task.Status.FAILED, error="stuck_loop: lease lost for task 1"
        )
        AutoReviewDispatch.objects.create(slug="org/app", pr_id=7, head_sha=_REVIEWED_HEAD, task=task)
        self._recorded_verdict()

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_lease_lost_review_that_recorded_nothing_is_still_redispatched(self) -> None:
        # The control for the guard above: without it, a sweep that skipped every
        # lease-lost review would pass that test for the wrong reason.
        ticket = self._reviewer_ticket()
        _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error="stuck_loop: lease lost for task 1")

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1

    def test_reviewer_ticket_with_a_failed_review_is_redispatched(self) -> None:
        ticket = self._reviewer_ticket()
        _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error="result_error: envelope missing")

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1
        assert DeferredQuestion.objects.count() == 0

    def test_reviewer_ticket_whose_review_completed_but_never_landed_is_redispatched(self) -> None:
        # The frozen half of the widening: the review task finished cleanly yet the ticket
        # never reached REVIEW_DELIVERED, and nothing is scheduled to advance it.
        ticket = self._reviewer_ticket()
        _finished_task(ticket, phase="reviewing", status=Task.Status.COMPLETED, hours_ago=48)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1

    def test_reviewer_ticket_is_redispatched_despite_its_open_pr(self) -> None:
        # A reviewer ticket's PR is its SUBJECT, not its work in flight — every one has
        # an open PR by definition, so an open-PR exclusion would re-narrow the sweep
        # straight back to author-only and the widening would be inert in production.
        ticket = self._reviewer_ticket()
        ticket.pull_requests.create(url="https://ex.com/org/app/pull/7", repo="org/app", iid="7")
        _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error="result_error: no verdict")

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1

    def test_reviewer_ticket_with_an_open_review_task_is_left_alone(self) -> None:
        ticket = self._reviewer_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.PENDING)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(phase="reviewing").count() == 1

    def test_reviewer_ticket_that_never_ran_is_left_alone(self) -> None:
        # No task at all means no phase to imply and no failure to repair — the sweep
        # must not invent work for a reviewer ticket it cannot prove is stuck.
        ticket = self._reviewer_ticket()

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.count() == 0

    def test_review_posted_reviewer_ticket_is_left_alone(self) -> None:
        ticket = self._reviewer_ticket()
        ticket.state = Ticket.State.REVIEW_DELIVERED
        ticket.save(update_fields=["state"])
        _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error="stale failure", hours_ago=48)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_delivered_review_whose_pushed_head_failed_is_redispatched(self) -> None:
        review = refused_review_at_pushed_head()

        assert redispatch_stuck_tickets() == 1
        assert review.ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1

    def test_a_delivered_review_failed_at_its_delivered_head_is_left_alone(self) -> None:
        ticket, _ = delivered_review()
        fail_review(Task.objects.create(ticket=ticket, session=ticket.sessions.first(), phase="reviewing"))

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_reviewer_ticket_at_the_iteration_cap_is_escalated_not_scheduled(self) -> None:
        ticket = self._reviewer_ticket()
        for i in range(max_phase_iterations()):
            # Distinct ENVIRONMENTAL reasons, so only the cap — not a stall — can halt it.
            _finished_task(
                ticket,
                phase="reviewing",
                status=Task.Status.FAILED,
                error=f"outage_death: unable to connect to api at host-{'z' * (i + 1)}",
            )

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0
        _assert_halted(ticket)


_NO_HEAD_REFUSAL = (
    "review verdict cannot be persisted: this review is answerable for org/app#7 but no pull request "
    "head is recorded for it, so the verdict would bind to no tree and no merge guard could ever read it"
)


class TestFinishedPrsMintNothing(TestCase):
    """The sweep minted reviews for merged/closed PRs and for states it did not know."""

    def _failed_reviewer(self, *, phase: str = "reviewing") -> Ticket:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            issue_url="https://ex.com/org/app/pull/7",
            extra={"reviewed_sha": _REVIEWED_HEAD},
        )
        _finished_task(ticket, phase=phase, status=Task.Status.FAILED, error="result_error: no verdict")
        return ticket

    def test_open_pr_is_read_before_the_write_window(self) -> None:
        ticket = self._failed_reviewer()
        baseline = len(connection.atomic_blocks)

        with pr_open_state(PrOpenState.OPEN) as host:
            assert redispatch_stuck_tickets() == 1

        assert host.atomic_depths == [baseline]
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1

    def test_merged_pr_is_read_before_the_write_window(self) -> None:
        ticket = self._failed_reviewer()
        baseline = len(connection.atomic_blocks)

        with pr_open_state(PrOpenState.MERGED) as host:
            assert redispatch_stuck_tickets() == 0

        ticket.refresh_from_db()
        assert host.atomic_depths == [baseline]
        assert ticket.state == Ticket.State.IGNORED

    def test_halted_reviewer_pr_is_read_before_the_write_window(self) -> None:
        ticket = self._halted_reviewer()
        baseline = len(connection.atomic_blocks)

        with pr_open_state(PrOpenState.MERGED) as host:
            assert redispatch_stuck_tickets() == 0

        ticket.refresh_from_db()
        assert host.atomic_depths == [baseline]
        assert ticket.state == Ticket.State.IGNORED
        assert DeferredQuestion.objects.count() == 0

    def test_unknown_pr_is_read_before_the_write_window(self) -> None:
        ticket = self._failed_reviewer()
        baseline = len(connection.atomic_blocks)

        with pr_open_state(PrOpenState.UNKNOWN) as host:
            assert redispatch_stuck_tickets() == 0

        assert host.atomic_depths == [baseline]
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_reviewer_ticket_whose_pr_is_merged_mints_no_task_and_is_retired(self) -> None:
        ticket = self._failed_reviewer()

        with pr_open_state(PrOpenState.MERGED):
            assert redispatch_stuck_tickets() == 0

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0
        assert DeferredQuestion.objects.count() == 0

    def test_a_reviewer_ticket_whose_pr_is_closed_mints_no_task_and_is_retired(self) -> None:
        ticket = self._failed_reviewer()

        with pr_open_state(PrOpenState.CLOSED):
            assert redispatch_stuck_tickets() == 0

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_an_open_pr_still_gets_its_review(self) -> None:
        ticket = self._failed_reviewer()

        with pr_open_state(PrOpenState.OPEN) as host:
            assert redispatch_stuck_tickets() == 1

        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1
        assert len(host.calls) == 1

    def _halted_reviewer(self, *, issue_url: str = "https://ex.com/org/app/pull/7") -> Ticket:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            issue_url=issue_url,
            extra={"reviewed_sha": _REVIEWED_HEAD},
        )
        for _ in range(3):
            _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error=_REAL_DEFECT, hours_ago=48)
        return ticket

    def test_an_unknown_state_reviewer_ticket_is_never_admitted_even_with_its_budget_spent(self) -> None:
        ticket = self._halted_reviewer()
        Ticket.objects.filter(pk=ticket.pk).update(state="retired_state_zz")

        with pr_open_state(PrOpenState.OPEN) as host:
            assert redispatch_stuck_tickets() == 0

        assert DeferredQuestion.objects.count() == 0
        assert host.calls == []
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_halted_reviewer_ticket_whose_pr_merged_is_retired_not_escalated(self) -> None:
        for iid, state in enumerate((PrOpenState.MERGED, PrOpenState.CLOSED)):
            with self.subTest(state=state):
                ticket = self._halted_reviewer(issue_url=f"https://ex.com/org/app/pull/{iid}")

                with pr_open_state(state) as host:
                    assert redispatch_stuck_tickets() == 0

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.IGNORED
                assert DeferredQuestion.objects.count() == 0
                assert host.calls == [ticket.issue_url]

    def test_a_halted_reviewer_ticket_whose_pr_is_open_is_still_escalated(self) -> None:
        ticket = self._halted_reviewer()

        with pr_open_state(PrOpenState.OPEN) as host:
            assert redispatch_stuck_tickets() == 0

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED
        _assert_halted(ticket)
        assert len(host.calls) == 1

    def test_a_halted_reviewer_ticket_whose_pr_state_is_unreadable_is_still_escalated(self) -> None:
        ticket = self._halted_reviewer()

        with pr_open_state(PrOpenState.UNKNOWN):
            assert redispatch_stuck_tickets() == 0

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED
        _assert_halted(ticket)

    def test_a_ticket_in_an_unknown_state_mints_no_task_and_warns(self) -> None:
        ticket = self._failed_reviewer()
        Ticket.objects.filter(pk=ticket.pk).update(state="retired_state_zz")

        with (
            pr_open_state(PrOpenState.OPEN),
            self.assertLogs("teatree.loop.stuck_ticket_redispatch", level="WARNING") as logs,
        ):
            assert redispatch_stuck_tickets() == 0

        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0
        assert any("retired_state_zz" in line for line in logs.output)

    def test_an_author_ticket_in_an_unknown_state_mints_no_task_and_warns(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED)
        _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error="outage_death: refused")
        Ticket.objects.filter(pk=ticket.pk).update(state="retired_state_zz")

        with self.assertLogs("teatree.loop.stuck_ticket_redispatch", level="WARNING") as logs:
            assert redispatch_stuck_tickets() == 0

        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0
        assert any("retired_state_zz" in line for line in logs.output)

    def test_an_unreadable_pr_state_mints_nothing_and_stays_admitted(self) -> None:
        ticket = self._failed_reviewer()

        with pr_open_state(PrOpenState.UNKNOWN):
            assert redispatch_stuck_tickets() == 0
        with pr_open_state(raises=True):
            assert redispatch_stuck_tickets() == 0

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED
        assert DeferredQuestion.objects.count() == 0
        with pr_open_state(PrOpenState.OPEN):
            assert redispatch_stuck_tickets() == 1

    def test_a_review_on_a_merged_pr_mints_nothing(self) -> None:
        ticket = self._failed_reviewer(phase="reviewing")

        with pr_open_state(PrOpenState.MERGED):
            assert redispatch_stuck_tickets() == 0

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_review_on_an_unreadable_pr_mints_nothing(self) -> None:
        ticket = self._failed_reviewer(phase="reviewing")

        with pr_open_state(PrOpenState.UNKNOWN):
            assert redispatch_stuck_tickets() == 0

        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def _refused_for_no_head(self, *, hours_ago: int) -> Ticket:
        ticket = Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url="https://ex.com/org/app/pull/7")
        task = _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error=_NO_HEAD_REFUSAL)
        TaskAttempt.objects.filter(task=task).update(started_at=timezone.now() - timedelta(hours=hours_ago))
        return ticket

    def test_a_review_refused_for_no_recorded_head_does_not_requalify_immediately(self) -> None:
        ticket = self._refused_for_no_head(hours_ago=0)

        with pr_open_state(PrOpenState.OPEN):
            assert redispatch_stuck_tickets() == 0

        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_headless_refusal_requalifies_once_it_has_aged_past_the_idle_threshold(self) -> None:
        ticket = self._refused_for_no_head(hours_ago=DEFAULT_STUCK_IDLE_HOURS + 1)

        with pr_open_state(PrOpenState.OPEN):
            assert redispatch_stuck_tickets() == 1

        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1

    def test_an_author_ticket_with_a_merged_pr_and_no_open_one_is_still_redispatched(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED)
        ticket.pull_requests.create(
            url="https://ex.com/org/app/pull/8", repo="org/app", iid="8", state=PullRequest.State.MERGED
        )

        assert redispatch_stuck_tickets() == 1

        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert DeferredQuestion.objects.count() == 0

    def test_an_author_ticket_with_only_a_closed_pr_is_still_redispatched(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED)
        ticket.pull_requests.create(
            url="https://ex.com/org/app/pull/8", repo="org/app", iid="8", state=PullRequest.State.CLOSED
        )

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1


class TestFailingCandidates(TestCase):
    """The sweep keyed on frozen, so a ticket that keeps FAILING never matched."""

    def test_recently_failed_ticket_is_redispatched_though_not_idle(self) -> None:
        # Fails, gets re-dispatched, fails again: churning, never idle, so the
        # idle-threshold predicate alone can never reach it.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error="outage_death: connection refused")

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1

    def test_recently_completed_phase_is_not_a_failing_candidate(self) -> None:
        # A clean, recent attempt is neither frozen nor failing — nothing to repair.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        _finished_task(ticket, phase="testing", status=Task.Status.COMPLETED)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_repeated_deterministic_failures_are_escalated_not_redispatched(self) -> None:
        # The storm case: re-dispatching into a failure that is the work's own defect
        # reproduces it. The recorded FailureKind is what makes the two
        # comparable — their free-text fingerprints differ, so the fingerprint stall
        # alone would keep re-running them until the cap.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for suffix in ("alpha", "beta"):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error=f"missing required evidence for phase 'testing': no tests_run in {suffix}",
            )

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0
        _assert_halted(ticket)

    def test_repeated_causeless_failures_are_redispatched_within_the_cap(self) -> None:
        # ``no_result_envelope`` is the ABSENCE of a cause — the run reported
        # nothing — so two of them are one silence repeated, not one defect. Halting here
        # declared four real phases doomed that later ran the same phase and succeeded.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for suffix in ("alpha", "beta"):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error=f"no_result_envelope: agent produced prose only in {suffix}",
            )

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert DeferredQuestion.objects.count() == 0

    def test_repeated_identical_causeless_failures_are_redispatched_too(self) -> None:
        # The real shape: the reason is a CONSTANT, so both attempts also share one
        # fingerprint — the FINGERPRINT stall, not just the kind stall, must let it through.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for _ in range(2):
            _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error=NO_ENVELOPE_ERROR)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert DeferredQuestion.objects.count() == 0

    def test_repeated_runtime_ceilings_are_redispatched_though_their_fingerprints_differ(self) -> None:
        # The sibling causeless kind, and the one the KIND-level drop actually
        # carries — the reason interpolates the breach, so the two fingerprint
        # differently and the fingerprint filter has nothing to drop. Only
        # ``_deterministic_kinds`` keeps this out of the two-strikes stall.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for seconds in (3601, 3722):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error=f"stuck_loop: runtime ceiling exceeded: ran {seconds}s without exiting",
            )

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert DeferredQuestion.objects.count() == 0

    def test_repeated_environmental_failures_are_redispatched_within_the_cap(self) -> None:
        # A transient/environmental failure is the environment's fault, not the work's,
        # so it stays retryable — bounded by the iteration cap, never by the kind stall.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for suffix in ("alpha", "beta"):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error=f"outage_death: unable to connect to api at {suffix}",
            )

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert DeferredQuestion.objects.count() == 0

    def test_two_verbatim_identical_environmental_failures_are_redispatched_not_frozen(self) -> None:
        # The text stall runs BEFORE the named-cause one, and compared every failure's
        # text — so an environmental fault that repeats VERBATIM (one harness traceback,
        # one unconfigured credential) froze the ticket at two, the exact halt the
        # named-cause check drops environmental kinds to refuse.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for _ in range(2):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error="outage_death: unable to connect to api",
            )

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1
        assert DeferredQuestion.objects.count() == 0

    def test_two_verbatim_identical_deterministic_failures_still_halt(self) -> None:
        # The other side of the same edit: dropping only the environmental rows must not
        # weaken the text stall for a defect that reproduces verbatim.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for _ in range(2):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error="the review found a real defect in the diff",
            )

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0
        _assert_halted(ticket)

    def test_two_closed_issue_refusals_halt_and_carry_their_own_name(self) -> None:
        # End to end: the pre-harness gate's refusal reaches the sweep as a NAMED
        # cause and the ticket is escalated, never re-offered. The halt itself is the
        # fingerprint stall's (one phase's two refusals are verbatim-identical, which
        # that check already caught); what the new kind adds is the name on the card —
        # left ``unclassified`` an operator reading the escalation sees no cause at all.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for _ in range(2):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error="issue_closed: refusing to dispatch t3:tester for ticket 7 (testing) — CLOSED (not_planned)",
            )

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0
        _assert_halted(ticket)
        kinds = {a.failure_kind for t in ticket.tasks.all() for a in t.attempts.all()}
        assert kinds == {FailureKind.ISSUE_CLOSED}

    def test_repeated_unclassified_failures_are_not_a_named_cause_stall(self) -> None:
        # ``unclassified`` is the ABSENCE of a name, so two unrelated failures both land
        # there. Treating that as one repeating defect would halt on a coincidence — the
        # text-based fingerprint stall is what compares those two.
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        for suffix in ("disk full on alpha", "assertion tripped in beta"):
            _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error=suffix)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1

    def test_a_deterministic_failure_followed_by_a_clean_run_is_not_a_stall(self) -> None:
        # Only two CONSECUTIVE named deterministic failures halt: a clean attempt after
        # them breaks the run, so the drain the sweep already performed still happens.
        ticket = _stuck_ticket(state=Ticket.State.CODED)
        for suffix in ("alpha", "beta"):
            _finished_task(
                ticket,
                phase="testing",
                status=Task.Status.FAILED,
                error=f"missing required evidence for phase 'testing': {suffix}",
                hours_ago=48,
            )
        _finished_task(ticket, phase="testing", status=Task.Status.COMPLETED, hours_ago=48)

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).count() == 1

    def test_a_failed_phase_whose_output_landed_is_not_a_failing_candidate(self) -> None:
        # The already-done redispatch flood (3366/3336/3352): a shipping task that lost
        # its lease AFTER opening the PR is a dead artifact, not a failing phase. The
        # frozen class had to wait out the idle threshold to reach it; the failing class
        # would fire on the very next tick, so the landing check has to sit here.
        ticket = _stuck_ticket(state=Ticket.State.SELF_REVIEWED, idle_hours=0)
        _finished_task(ticket, phase="shipping", status=Task.Status.FAILED, error="stuck_loop: lease lost")
        ticket.pull_requests.create(
            url="https://ex.com/o/a/pull/9", repo="o/a", iid="9", state=PullRequest.State.MERGED
        )

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_failed_phase_with_no_landing_evidence_is_still_a_candidate(self) -> None:
        # The control for the guard above: without it, a sweep that skipped every
        # shipping failure would pass that test for the wrong reason.
        ticket = _stuck_ticket(state=Ticket.State.SELF_REVIEWED, idle_hours=0)
        _finished_task(ticket, phase="shipping", status=Task.Status.FAILED, error="stuck_loop: lease lost")

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="shipping", status=Task.Status.PENDING).count() == 1

    def test_a_deterministic_shipping_failure_with_a_stray_pr_is_still_failing(self) -> None:
        # The opposite direction: a landed PR proves SOME push succeeded, not that
        # THIS attempt's push gate refusal did. Only a LEASE_LOST failure may trust the
        # artifact half of the landing evidence; any other failure kind must still surface.
        ticket = _stuck_ticket(state=Ticket.State.SELF_REVIEWED, idle_hours=0)
        _finished_task(
            ticket, phase="shipping", status=Task.Status.FAILED, error="result_error: the push gate refused the branch"
        )
        ticket.pull_requests.create(
            url="https://ex.com/o/a/pull/9", repo="o/a", iid="9", state=PullRequest.State.MERGED
        )

        assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="shipping", status=Task.Status.PENDING).count() == 1

    def test_a_repeating_shipping_failure_after_a_merged_pr_is_halted_by_the_budget(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.SELF_REVIEWED, idle_hours=0)
        ticket.pull_requests.create(
            url="https://ex.com/o/a/pull/9", repo="o/a", iid="9", state=PullRequest.State.MERGED
        )
        for _ in range(2):
            _finished_task(ticket, phase="shipping", status=Task.Status.FAILED, error=_ALREADY_LANDED)

        assert redispatch_stuck_tickets() == 0
        _assert_halted(ticket)


class TestEveryClassPassesTheBudget(TestCase):
    """Acceptance: no re-dispatch path reaches a scheduler without the repair budget.

    The widening's safety rests entirely on the budget being on the ONE path both
    classes and both roles take. A second path that scheduled directly would be the
    defect, and it would be invisible to the per-class tests above — each of those
    asserts a candidate IS drained, which a bypassing path satisfies just as well.
    Halting the budget for every candidate is what makes a bypass observable.
    """

    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))

    def _candidates_of_every_class(self) -> None:
        frozen_author = _stuck_ticket(state=Ticket.State.PLAN_RECORDED)
        failing_author = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        _finished_task(failing_author, phase="testing", status=Task.Status.FAILED, error="outage_death: refused")
        for number, phase in enumerate(("reviewing", "e2e_reviewing"), start=1):
            reviewer = Ticket.objects.create(
                role=Ticket.Role.REVIEWER,
                issue_url=f"https://ex.com/o/a/pull/{number}",
                extra={"reviewed_sha": _REVIEWED_HEAD},
            )
            _finished_task(reviewer, phase=phase, status=Task.Status.FAILED, error="outage_death: refused")
        assert Ticket.objects.count() == 4
        assert frozen_author.tasks.count() == 0

    def test_a_halting_budget_stops_every_candidate_class(self) -> None:
        self._candidates_of_every_class()
        with patch(
            "teatree.loop.stuck_ticket_redispatch._budget_halt_reason",
            return_value="halted by the budget",
        ):
            assert redispatch_stuck_tickets() == 0

        assert Task.objects.filter(status__in=Task.Status.active()).count() == 0
        for ticket in Ticket.objects.all():
            _assert_halted(ticket)
        assert DeferredQuestion.objects.count() == 0

    def test_the_same_candidates_are_all_drained_when_the_budget_allows(self) -> None:
        # The control: without it, a sweep that silently found NO candidates would pass
        # the halting assertion above for the wrong reason.
        self._candidates_of_every_class()

        assert redispatch_stuck_tickets() == 4
        assert Task.objects.filter(status=Task.Status.PENDING).count() == 4


class TestOperatorCancelledTickets(TestCase):
    """A cancellation is a DECISION, and the drain must not undo it.

    Cancelling a task leaves exactly the shape both admission predicates match — a
    non-terminal ticket, nothing in flight, a failed newest attempt — so the sweep
    re-queued the same phase on the next tick and the operator's decline lasted one
    tick. Two cancels were needed to halt it, and only by exhausting the repair
    budget, which reports a doomed phase rather than an honoured decision.
    """

    def _cancelled_ticket(self, *, state: str = Ticket.State.CODED, idle_hours: int = 0) -> Ticket:
        ticket = _stuck_ticket(state=state, idle_hours=idle_hours)
        self._cancel(ticket)
        return ticket

    @staticmethod
    def _cancel(ticket: Ticket) -> None:
        """What `t3 <overlay> tasks cancel` leaves behind: a failed attempt plus a named task."""
        task = _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error=f"{CANCELLED_PREFIX}not now")
        task.fail(reason=f"{CANCELLED_PREFIX}not now", by_holder=False)

    def test_a_cancelled_phase_is_not_redispatched(self) -> None:
        ticket = self._cancelled_ticket()

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_second_cancel_is_honoured_rather_than_escalated(self) -> None:
        """One cancel suffices, so the budget never runs out.

        Two cancels used to be what stopped the sweep, and only by exhausting the
        repair budget — which pages the operator with "this phase is doomed" about a
        phase they deliberately stopped.
        """
        ticket = self._cancelled_ticket()
        self._cancel(ticket)

        assert redispatch_stuck_tickets() == 0
        assert DeferredQuestion.objects.count() == 0

    def test_the_idle_class_does_not_reach_it_either(self) -> None:
        """Ageing past the idle threshold is not "something changed"."""
        ticket = self._cancelled_ticket(idle_hours=DEFAULT_STUCK_IDLE_HOURS * 8)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_a_newer_failure_puts_the_ticket_back_in_play(self) -> None:
        """The NEWEST task decides — a cancel the pipeline moved past is not the last word."""
        ticket = self._cancelled_ticket()
        _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error="outage_death: refused")

        assert redispatch_stuck_tickets() == 1

    def test_an_uncancelled_failure_of_the_same_shape_is_still_redispatched(self) -> None:
        """The control: without it, a sweep finding no candidates would pass for the wrong reason."""
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error="outage_death: refused")

        assert redispatch_stuck_tickets() == 1

    def test_a_cancelled_reviewer_ticket_is_not_redispatched(self) -> None:
        """The guard is asked for EVERY live ticket, reviewer role included — not just author's."""
        ticket = Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url="https://ex.com/org/app/pull/9")
        task = _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error=f"{CANCELLED_PREFIX}not now")
        task.fail(reason=f"{CANCELLED_PREFIX}not now", by_holder=False)

        assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0

    def test_newer_other_phase_record_does_not_undo_coding_cancel(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.PLAN_RECORDED, idle_hours=0)
        coding = _finished_task(ticket, phase="coding", status=Task.Status.FAILED, error=f"{CANCELLED_PREFIX}stop")
        coding.fail(reason=f"{CANCELLED_PREFIX}stop", by_holder=False)
        _finished_task(ticket, phase="reviewing", status=Task.Status.COMPLETED, hours_ago=48)

        assert redispatch_stuck_tickets() == 0
        assert not ticket.tasks.filter(phase="coding", status=Task.Status.PENDING).exists()


class TestCompletedReviewNoCoding(TestCase):
    def test_incident_replay_guards_the_mint_until_a_guard_is_lifted(self) -> None:
        with TemporaryDirectory() as temp:
            checkout = Path(temp) / "checkout"
            _init_repo_with_branch(checkout, branch="feature", commits_ahead=3)
            head = run_strict(repo=str(checkout), args=["rev-parse", "HEAD"])
            ticket = _stuck_ticket(state=Ticket.State.PLAN_RECORDED, idle_hours=0)
            Worktree.objects.create(
                ticket=ticket,
                overlay=ticket.overlay,
                repo_path="test/repo",
                branch="feature",
                extra={"worktree_path": str(checkout)},
            )
            coding = _finished_task(ticket, phase="coding", status=Task.Status.FAILED, error=f"{CANCELLED_PREFIX}stop")
            coding.fail(reason=f"{CANCELLED_PREFIX}stop", by_holder=False)
            record_review_context_for_test(ticket)
            record_maker_review_for_test(ticket, head)
            review = Task.objects.create(
                ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing"
            )
            review.claim(claimed_by="operator")
            call_command(
                "tasks",
                "record-attempt",
                str(review.pk),
                json.dumps(self_review_result("merge_safe", reviewed_sha=head)),
                claim_token=claim_generation(review),
                stdout=StringIO(),
            )
            assert review.attempts.latest("pk").result["recording_source"] == "hand"
            review.refresh_from_db()
            assert review.status == Task.Status.COMPLETED
            guards = (
                (Ticket, "newest_phase_task_was_cancelled"),
                (stuck_ticket_redispatch, "_merge_safe_review_after_plan"),
                (Ticket, "newest_task_recorded_by_hand"),
            )

            assert redispatch_stuck_tickets() == 0
            for kept in guards:
                with ExitStack() as patched:
                    for owner, guard in guards:
                        if (owner, guard) != kept:
                            patched.enter_context(patch.object(owner, guard, return_value=False))
                    assert redispatch_stuck_tickets() == 0, f"{kept[1]} alone did not hold"
            with ExitStack() as patched:
                for owner, guard in guards:
                    patched.enter_context(patch.object(owner, guard, return_value=False))
                assert redispatch_stuck_tickets() == 1

            assert ticket.tasks.filter(phase="coding", status=Task.Status.PENDING).count() == 1

    def test_a_newer_hand_record_keeps_an_older_failed_coding_attempt_from_reminting(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.PLAN_RECORDED, idle_hours=0)
        _finished_task(ticket, phase="coding", status=Task.Status.FAILED, error="outage_death: old run")
        plan = _finished_task(ticket, phase="planning", status=Task.Status.COMPLETED)
        plan.attempts.update(result={"recording_source": "hand"})

        assert redispatch_stuck_tickets() == 0
        assert not ticket.tasks.filter(phase="coding", status=Task.Status.PENDING).exists()

    def test_a_newer_worker_record_still_lets_a_failed_coding_attempt_remint(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.PLAN_RECORDED, idle_hours=0)
        _finished_task(ticket, phase="coding", status=Task.Status.FAILED, error="outage_death: old run")
        _finished_task(ticket, phase="planning", status=Task.Status.COMPLETED)

        assert redispatch_stuck_tickets() == 1

    def test_an_unreadable_checkout_head_does_not_abort_the_sweep_for_other_tickets(self) -> None:
        with TemporaryDirectory() as not_a_repo:
            reviewed = _stuck_ticket(state=Ticket.State.PLAN_RECORDED, idle_hours=0)
            Worktree.objects.create(
                ticket=reviewed,
                overlay=reviewed.overlay,
                repo_path="test/repo",
                branch="feature",
                extra={"worktree_path": not_a_repo},
            )
            review = _finished_task(reviewed, phase="reviewing", status=Task.Status.COMPLETED)
            review.attempts.update(result={"review_verdict": {"verdict": "merge_safe", "reviewed_sha": "a" * 40}})
            frozen = _stuck_ticket(state=Ticket.State.WORK_STARTED)

            assert redispatch_stuck_tickets() == 1
            assert frozen.tasks.filter(phase="planning", status=Task.Status.PENDING).exists()

    def test_merge_safe_at_head_after_plan_blocks_generic_coding(self) -> None:
        with TemporaryDirectory() as checkout:
            repo = Path(checkout)

            def git(*args: str) -> str:
                return run_strict(repo=str(repo), args=list(args))

            git("init", "-b", "main")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Test")
            (repo / "work.txt").write_text("base\n")
            git("add", "work.txt")
            git("commit", "-m", "base")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            ticket = _stuck_ticket(state=Ticket.State.PLAN_RECORDED, idle_hours=0)
            Worktree.objects.create(
                ticket=ticket,
                overlay=ticket.overlay,
                repo_path="test/repo",
                branch="main",
                extra={"worktree_path": str(repo)},
            )
            _finished_task(ticket, phase="coding", status=Task.Status.FAILED, error="outage_death: old run")
            for index in range(3):
                (repo / "work.txt").write_text(f"change {index}\n")
                git("add", "work.txt")
                git("commit", "-m", f"change {index}")
            assert git("rev-list", "--count", "origin/main..HEAD") == "3"
            review = _finished_task(ticket, phase="reviewing", status=Task.Status.COMPLETED)
            review.attempts.update(
                result={"review_verdict": {"verdict": "merge_safe", "reviewed_sha": git("rev-parse", "HEAD")}}
            )

            assert redispatch_stuck_tickets() == 0
            assert not ticket.tasks.filter(phase="coding", status=Task.Status.PENDING).exists()
            (repo / "work.txt").write_text("change after review\n")
            git("add", "work.txt")
            git("commit", "-m", "change after review")
            assert redispatch_stuck_tickets() == 1


class TestAHaltEscalationIsAboutTheBoxNotTheOwner(TestCase):
    """A halt escalation is the box reporting its OWN health — the class is already INTERNAL.

    `repair-stall`, `repair-cap` and `reoffer-budget` all record `INTERNAL` with an indexed
    `dedupe_marker`; the stuck-redispatch halt was the sibling that did neither. It DM'd the
    owner a question about a re-dispatch budget they cannot answer, and deduped by scanning
    the question TEXT — so the marker had to live in the human-facing sentence and every
    sweep paid an unindexed `contains` over every question ever recorded.
    """

    def _escalated_ticket(self) -> Ticket:
        ticket = _stuck_ticket(state=Ticket.State.WORK_STARTED)
        for i in range(max_phase_iterations()):
            session = Session.objects.create(ticket=ticket, agent_id="planning")
            task = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.FAILED)
            attempt = TaskAttempt.objects.create(
                task=task, ended_at=timezone.now(), exit_code=1, error=f"planning failed run {'x' * (i + 1)}"
            )
            TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - timedelta(hours=48))
        redispatch_stuck_tickets()
        return ticket

    def test_halt_is_health_only_and_a_new_task_reopens_the_sweep(self) -> None:
        ticket = self._escalated_ticket()
        ticket.refresh_from_db()
        assert DeferredQuestion.objects.count() == 0
        assert ticket.extra["stuck_halt"]["newest_task"] == ticket.tasks.order_by("-pk").first().pk
        assert len([signal for signal in collect_signals().signals if signal.kind == "halted_retries"]) == 1

        with patch("teatree.loop.stuck_ticket_redispatch._budget_halt_reason") as budget:
            assert redispatch_stuck_tickets() == 0
            budget.assert_not_called()

        _finished_task(ticket, phase="planning", status=Task.Status.FAILED, error="new failure")
        assert not [signal for signal in collect_signals().signals if signal.kind == "halted_retries"]
        with patch("teatree.loop.stuck_ticket_redispatch._budget_halt_reason", return_value=None):
            assert redispatch_stuck_tickets() == 1
        assert ticket.tasks.filter(phase="planning", status=Task.Status.PENDING).count() == 1

    def test_the_halt_has_no_owner_question(self) -> None:
        ticket = self._escalated_ticket()
        _assert_halted(ticket)
        assert DeferredQuestion.objects.count() == 0


class TestRepeatedUnrecordableReviewsHaltTheRedispatch(TestCase):
    """While the refusal was ``unclassified``, ``stall_kinds`` DROPPED it.

    The two seams that refuse an unrecordable review word it differently — the gate refuses
    a dispatch, the recorder refuses a returned verdict on the mid-run stamp race — so two
    of them fingerprint differently and the TEXT stall cannot see them. Only the shared
    KIND makes them comparable, which is what naming it buys; the pair below is therefore
    deliberately NOT text-identical, or the fingerprint stall would halt regardless and the
    test would prove nothing.
    """

    def _reviewer_ticket_with_no_head(self) -> Ticket:
        return Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url="https://ex.com/org/app/pull/4225")

    def _gate_refusal(self) -> str:
        return f"{REVIEW_UNRECORDABLE_PREFIX}refusing to dispatch the reviewer for org/app#4225 — no head recorded"

    def _recorder_refusal(self) -> str:
        return (
            f"{REVIEW_UNRECORDABLE_PREFIX}review verdict cannot be persisted: this review is answerable for "
            "org/app#4225 but no pull request head is recorded for it"
        )

    def _fail(self, ticket: Ticket, error: str) -> None:
        task = _finished_task(ticket, phase="reviewing", status=Task.Status.FAILED, error=error)
        TaskAttempt.objects.filter(task=task).update(
            started_at=timezone.now() - timedelta(hours=DEFAULT_STUCK_IDLE_HOURS + 1)
        )

    def test_two_differently_worded_refusals_still_halt_because_the_kind_is_shared(self) -> None:
        ticket = self._reviewer_ticket_with_no_head()
        self._fail(ticket, self._recorder_refusal())
        self._fail(ticket, self._gate_refusal())

        with pr_open_state(PrOpenState.OPEN):
            assert redispatch_stuck_tickets() == 0
        assert ticket.tasks.filter(status=Task.Status.PENDING).count() == 0
        _assert_halted(ticket)

    def test_the_pair_is_genuinely_not_text_identical(self) -> None:
        """Guards the guard: if the two texts ever converge, the test above goes vacuous."""
        ticket = self._reviewer_ticket_with_no_head()
        self._fail(ticket, self._recorder_refusal())
        self._fail(ticket, self._gate_refusal())

        fingerprints = {attempt.error_fingerprint for attempt in TaskAttempt.objects.all()}
        assert len(fingerprints) == 2

    def test_one_refusal_alone_does_not_halt(self) -> None:
        """The halt is two CONSECUTIVE ones — a single refusal must not freeze the ticket."""
        ticket = self._reviewer_ticket_with_no_head()
        self._fail(ticket, self._gate_refusal())

        with pr_open_state(PrOpenState.OPEN):
            assert redispatch_stuck_tickets() == 1


class TestAFrozenFactoryAndTheCancelRace(TestCase):
    """A cancel stays a cancel through a lease loss, and escalation survives a freeze."""

    def test_an_uncancelled_failure_is_redispatched_when_not_frozen(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        _finished_task(ticket, phase="testing", status=Task.Status.FAILED, error="outage_death: refused")

        assert redispatch_stuck_tickets() == 1

    def test_cancel_then_lease_loss_is_not_redispatched(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.CODED, idle_hours=0)
        session = Session.objects.create(ticket=ticket, agent_id="testing")
        stale = Task.objects.create(ticket=ticket, session=session, phase="testing", status=Task.Status.CLAIMED)
        call_command("tasks", "cancel", stale.pk, confirm=True, reason="not wanted", stop=True)
        lease_lost = HarnessOutcome(agent_text="", result_message=None, stuck_reason="lease lost", lease_lost=True)
        _record_stuck_outcome(stale, lease_lost, stuck_reason="lease lost")
        tasks_before = Task.objects.count()

        assert redispatch_stuck_tickets() == 0
        assert Task.objects.count() == tasks_before

    def test_escalation_still_fires_while_frozen(self) -> None:
        ticket = _stuck_ticket(state=Ticket.State.WORK_STARTED)
        for i in range(max_phase_iterations()):
            task = _finished_task(
                ticket, phase="planning", status=Task.Status.FAILED, error=f"planning failed run {'x' * (i + 1)}"
            )
            TaskAttempt.objects.filter(task=task).update(started_at=timezone.now() - timedelta(hours=48))
        Mode.objects.create(name="frozen-redispatch-test", entries={"dispatch": False, "dream": True})
        set_mode_override("frozen-redispatch-test", reason="test")

        assert redispatch_stuck_tickets() == 0
        _assert_halted(ticket)
