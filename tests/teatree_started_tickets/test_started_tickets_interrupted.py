"""A run killed from outside and a halt made only of infrastructure failures never move a ticket backwards."""

import datetime as dt
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, HEAD_SUPERSEDED_PREFIX, INTERRUPTED_RETRIES
from teatree.core.models import ReviewVerdict, Task, TaskAttempt, Ticket
from teatree.core.models.usage_window_state import CHECKPOINT_PARKED_PREFIX
from teatree.core.repair_loop import max_phase_iterations
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.started_tickets import phases, recovery
from teatree.started_tickets.verdict import Context, Kind, classify
from tests.teatree_started_tickets.test_started_tickets import (
    _DEFECT,
    _fail_the_investigation,
    _failed,
    _outcome_of,
    _owner_questions,
    _pending,
    _started,
)

KILLED = "claude_agent_sdk._errors.ProcessError: Command failed with exit code -15 (exit code: -15)"
CRASHED = "Traceback (most recent call last):\n  File 'pr.py'\nImproperlyConfigured: Multiple overlays found"
VENUE_LIMIT = "review_venue_limit: the read-only shell refused git rev-parse HEAD"
_SLUG = "example-group/tooling/example-factory"
_HEAD = "b" * 40


def _tested_with_work(number: int) -> Ticket:
    ticket = _started(number, state=Ticket.State.TESTED)
    ticket.merge_extra(set_keys={"tests_passed": True})
    ReviewVerdict.record(
        pr_id=number, slug=_SLUG, reviewed_sha=_HEAD, verdict="merge_safe", reviewer_identity="factory-critic"
    )
    return ticket


def _work_kept(ticket: Ticket) -> None:
    ticket.refresh_from_db()
    assert ticket.state == Ticket.State.TESTED
    assert ticket.extra.get("tests_passed") is True
    assert ReviewVerdict.objects.filter(pr_id=int(ticket.issue_url.rsplit("/", 1)[1]), verdict="merge_safe").exists()
    assert not ticket.tasks.filter(phase="planning").exists()


class TestARunKilledFromOutsideSpendsNoPhaseBudget(TestCase):
    def test_five_killed_reviews_neither_halt_nor_re_plan_a_tested_ticket(self) -> None:
        ticket = _tested_with_work(1901)
        for _ in range(5):
            _failed(ticket, "reviewing", error=KILLED, hours_ago=0)

        assert phases.phase_attempts(ticket, "reviewing") == []
        assert classify(ticket, Context.build()).kind is not Kind.HALTED
        _outcome_of(ticket)
        _work_kept(ticket)

    def test_a_superseded_head_never_spends_the_remaining_started_ticket_review(self) -> None:
        ticket = _tested_with_work(1913)
        cap = max_phase_iterations(ticket, "reviewing")
        for index in range(cap - 1):
            _failed(ticket, "reviewing", error=f"review_venue_limit: {chr(97 + index)}", hours_ago=0)
        dropped = _failed(ticket, "reviewing", error=f"{HEAD_SUPERSEDED_PREFIX}the target advanced", hours_ago=0)

        assert classify(ticket, Context.build()).kind is not Kind.HALTED
        assert dropped.attempts.count() == 1

        _failed(ticket, "reviewing", error=CRASHED, hours_ago=0)
        verdict = classify(ticket, Context.build())
        assert verdict.kind is Kind.HALTED
        assert f"iteration cap ({cap}/{cap})" in verdict.reason
        assert _outcome_of(ticket).action.startswith("re-ran reviewing once")

    def test_drain_checkpoints_spend_no_phase_budget(self) -> None:
        ticket = _tested_with_work(1902)
        for _ in range(5):
            task = _failed(
                ticket, "reviewing", error=f"{CHECKPOINT_PARKED_PREFIX}checkpoint: generation abc is draining"
            )
            Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

        assert phases.phase_attempts(ticket, "reviewing") == []
        _outcome_of(ticket)
        _work_kept(ticket)


class TestAHaltWithoutAContentFailureReRunsThePhase(TestCase):
    def test_a_cap_reached_by_crashes_and_venue_limits_re_runs_review_and_keeps_the_tested_work(self) -> None:
        ticket = _tested_with_work(1903)
        for error in (CRASHED, VENUE_LIMIT, CRASHED, VENUE_LIMIT, CRASHED):
            _failed(ticket, "reviewing", error=error, hours_ago=0)

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("re-ran reviewing once"), outcome
        assert [task.phase for task in _pending(ticket)] == ["reviewing"]
        _work_kept(ticket)
        assert _owner_questions() == []

    def test_a_stall_on_one_factory_crash_re_runs_shipping_without_a_rework(self) -> None:
        ticket = _started(1904, state=Ticket.State.SELF_REVIEWED)
        for _ in range(2):
            _failed(ticket, "shipping", error=CRASHED, hours_ago=0)

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert [task.phase for task in _pending(ticket)] == ["shipping"]

    def test_a_content_failure_in_the_window_is_investigated_and_never_re_run(self) -> None:
        ticket = _started(1905, state=Ticket.State.TESTED)
        for error in (CRASHED, _DEFECT, CRASHED, VENUE_LIMIT, CRASHED):
            _failed(ticket, "reviewing", error=error, hours_ago=0)

        _outcome_of(ticket)

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert ticket.tasks.filter(phase="coding").count() == 0

    def test_one_re_run_and_one_investigation_without_progress_reach_the_owner_card(self) -> None:
        ticket = _started(1906, state=Ticket.State.SELF_REVIEWED)
        for _ in range(2):
            ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
            _failed(ticket, "shipping", error=CRASHED, hours_ago=0)
            _failed(ticket, "shipping", error=CRASHED, hours_ago=0)
            _outcome_of(ticket)

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert _owner_questions() == []
        _fail_the_investigation(ticket)
        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert not ticket.tasks.filter(phase="planning").exists()
        [question] = _owner_questions()
        assert "ran a debugging task on shipping" in question.evidence["quoted"]


class TestARunKilledOnEveryRetryRecoversWithoutAReplan(TestCase):
    def _killed_until_core_halts(self, ticket: Ticket) -> Task:
        [task] = _pending(ticket) or [ticket.schedule_review()]
        for _ in range(INTERRUPTED_RETRIES + 1):
            Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=KILLED)
            requeue_transient_failed()
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        return task

    def test_core_halts_then_the_phase_is_re_run_once_and_then_parked(self) -> None:
        ticket = _tested_with_work(1907)
        clock = {"now": timezone.now()}
        with patch("django.utils.timezone.now", side_effect=lambda: clock["now"]):
            self._killed_until_core_halts(ticket)
            _outcome_of(ticket)
            clock["now"] += dt.timedelta(minutes=31)
            outcome = _outcome_of(ticket)
            assert [task.phase for task in _pending(ticket)] == ["reviewing"], outcome
            self._killed_until_core_halts(ticket)
            ticket.refresh_from_db()
            assert ticket.extra[recovery.RECOVERY_KEY][recovery.INTERRUPTION]["retries"] == 1
            clock["now"] += dt.timedelta(minutes=31)
            outcome = _outcome_of(ticket)

            assert outcome.action.startswith("parked"), outcome
            assert _pending(ticket) == []
            _work_kept(ticket)
            assert _owner_questions() == []
