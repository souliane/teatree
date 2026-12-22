"""A review its venue cannot run uses bounded operational recovery, never an owner card; a repeated one is reported."""

import datetime as dt
import re
import string
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.modelkit.task_failure_taxonomy import VENUE_LIMIT_PREFIX
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.seam_default.overlay import DefaultOverlay
from teatree.started_tickets import intake, venue_limits
from teatree.started_tickets.recovery import RECOVERY_KEY
from teatree.started_tickets.sweep import sweep
from tests.teatree_started_tickets.test_started_tickets import (
    _DEFECT,
    _OVERLAY,
    _failed,
    _outcome_of,
    _owner_questions,
    _pending,
    _started,
)

_LIMIT = "the test suite and CI logs cannot be read from this venue"
_VENUE_LIMIT = f"review_venue_limit: {_LIMIT}"
_BLOCKER_ACTION = "a factory blocker: the same venue limit repeated"


_NO_HARNESS = f"No available harness among the candidates: other_harness: not registered; claude_sdk: {_VENUE_LIMIT}"
_NO_HARNESS_AT_ALL = "No available harness among the candidates: other_harness: not registered"


def _distinct_reason(index: int) -> str:
    return f"{_VENUE_LIMIT} (probe {string.ascii_lowercase[index]})"


def _limited_attempt(ticket: Ticket, error: str = _VENUE_LIMIT) -> Task:
    ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
    return _failed(ticket, "reviewing", hours_ago=0, error=error)


def _planning(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(phase="planning"))


def _blockers() -> list[HealthSignal]:
    return [signal for signal in DefaultOverlay().get_health_signals() if signal.kind == "review_blocker"]


def _report_blocker(ticket: Ticket) -> None:
    _limited_attempt(ticket)
    _limited_attempt(ticket)
    sweep()


def _after_cooldown(ticket: Ticket):
    _outcome_of(ticket)
    ticket.refresh_from_db()
    after = dt.datetime.fromisoformat(ticket.extra[RECOVERY_KEY]["capability"]["after"])
    with patch("django.utils.timezone.now", return_value=after + dt.timedelta(seconds=1)):
        return _outcome_of(ticket)


_DRY = "would recover automatically: re-run once if the run left nothing to judge, else park internally"


def _retried_once_then_parked(ticket: Ticket, error: str = _VENUE_LIMIT, *, then: str | None = None) -> None:
    failed = _limited_attempt(ticket, error)
    first = _after_cooldown(ticket)
    if error == _VENUE_LIMIT:
        assert failed.attempts.get().failure_kind == "venue_limit"
    ticket.refresh_from_db()
    assert "retrying reviewing" in first.action
    assert ticket.state == Ticket.State.TESTED
    assert [task.phase for task in _pending(ticket)] == ["reviewing"]

    _limited_attempt(ticket, then or error)
    second = _after_cooldown(ticket)

    ticket.refresh_from_db()
    assert second.action.startswith("parked"), second.action
    assert ticket.state == Ticket.State.TESTED
    assert _pending(ticket) == []
    assert _planning(ticket) == []
    assert "factory_started_ticket_rounds" not in ticket.extra
    assert _owner_questions() == []


class TestAVenueLimitIsRetriedOnceAndNeverReplanned(TestCase):
    def test_a_venue_limited_review_is_retried_once_then_parked_where_it_is(self) -> None:
        _retried_once_then_parked(_started(370, state=Ticket.State.TESTED), then=_distinct_reason(1))

    def test_the_dry_run_says_it_would_re_run_once_rather_than_rework(self) -> None:
        ticket = _started(371, state=Ticket.State.TESTED)
        for index in range(2):
            _limited_attempt(ticket, _distinct_reason(index))

        [outcome] = sweep(dry_run=True)

        assert outcome.action == _DRY
        assert _pending(ticket) == []

    def test_a_core_repair_stall_over_venue_limits_retries_instead_of_replanning(self) -> None:
        ticket = _started(372, state=Ticket.State.TESTED)
        failed = _limited_attempt(ticket)
        core_halt = DeferredQuestion.record(
            "phase 'reviewing' stalled on identical failures",
            dedupe_marker=f"repair-stall:{ticket.pk}:reviewing",
            task_session=failed.session,
            parked_task=failed,
        )

        _after_cooldown(ticket)

        core_halt.refresh_from_db()
        assert [task.phase for task in _pending(ticket)] == ["reviewing"]
        assert _planning(ticket) == []
        assert core_halt.dismissed_at is not None

    def test_the_park_is_internal_and_names_the_venue_limit(self) -> None:
        ticket = _started(373, state=Ticket.State.TESTED)
        _limited_attempt(ticket, _distinct_reason(0))
        _after_cooldown(ticket)
        _limited_attempt(ticket, _distinct_reason(1))
        [dry] = sweep(dry_run=True)

        outcome = _after_cooldown(ticket)

        ticket.refresh_from_db()
        [question] = DeferredQuestion.internal_pending()
        assert dry.action == _DRY
        assert outcome.action.startswith("parked")
        assert ticket.state == Ticket.State.TESTED
        assert _pending(ticket) == []
        assert _planning(ticket) == []
        assert _LIMIT in question.evidence["failure"]
        assert _owner_questions() == []


class TestAGenuineFailureIsInvestigated(TestCase):
    def test_two_identical_defects_after_a_venue_limit_are_investigated_and_never_sent_back_to_coding(self) -> None:
        ticket = _started(374, state=Ticket.State.TESTED)
        _limited_attempt(ticket)
        _failed(ticket, "reviewing", hours_ago=0, error=_DEFECT)
        _failed(ticket, "reviewing", hours_ago=0, error=_DEFECT)

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("investigating:")
        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert ticket.state == Ticket.State.TESTED
        assert TaskAttempt.objects.filter(task__ticket=ticket).count() == 3


def test_the_limits_the_reviewer_returned_are_read_whole_and_not_from_its_flattened_error_text() -> None:
    attempt = TaskAttempt(
        error=f"{VENUE_LIMIT_PREFIX}the CI logs cannot be read",
        result={"review_venue_limit": {"limits": ["the CI logs cannot be read", _LIMIT]}},
    )

    assert venue_limits.reasons(attempt) == ["the CI logs cannot be read", _LIMIT]


@pytest.mark.parametrize(
    "result", [{}, {"review_venue_limit": {"limits": []}}, {"review_venue_limit": {"limits": ["  "]}}]
)
def test_a_row_that_kept_no_usable_limits_is_read_back_from_its_error_text(result: dict[str, object]) -> None:
    attempt = TaskAttempt(error=f"{VENUE_LIMIT_PREFIX}{_LIMIT}", result=result)

    assert venue_limits.reasons(attempt) == [_LIMIT]


class TestARepeatedVenueLimitIsReportedAsAFactoryBlocker(TestCase):
    def test_two_identical_limits_in_a_row_are_reported_and_create_no_card_and_no_task(self) -> None:
        ticket = _started(381, state=Ticket.State.TESTED)
        _limited_attempt(ticket)
        _limited_attempt(ticket)

        outcome = _outcome_of(ticket)

        assert outcome.action == f"reported {_BLOCKER_ACTION}"
        assert len(_blockers()) == 1
        assert _pending(ticket) == []
        assert _owner_questions() == []

    def test_reporting_the_blocker_retires_core_halt_question_so_a_recovered_review_is_not_replanned(self) -> None:
        ticket = _started(387, state=Ticket.State.TESTED)
        _limited_attempt(ticket)
        failed = _limited_attempt(ticket)
        core_halt = DeferredQuestion.record(
            "phase 'reviewing' stalled on identical failures",
            dedupe_marker=f"repair-stall:{ticket.pk}:reviewing",
            task_session=failed.session,
            parked_task=failed,
        )

        sweep()

        core_halt.refresh_from_db()
        assert core_halt.dismissed_at is not None
        assert _owner_questions() == []
        assert _pending(ticket) == []

    def test_the_dry_run_says_it_would_report_the_blocker_and_records_nothing(self) -> None:
        ticket = _started(382, state=Ticket.State.TESTED)
        _limited_attempt(ticket)
        _limited_attempt(ticket)

        [outcome] = sweep(dry_run=True)

        assert outcome.action == f"would report {_BLOCKER_ACTION}"
        assert _blockers() == []
        assert _owner_questions() == []

    def test_the_blocker_is_a_health_signal_naming_the_ticket_the_reasons_and_the_lever(self) -> None:
        ticket = _started(383, state=Ticket.State.TESTED)

        _report_blocker(ticket)

        [signal] = _blockers()
        assert signal.severity == "warning"
        assert signal.fingerprint.startswith(f"review-blocker:{ticket.pk}:")
        assert ticket.issue_url in signal.summary
        assert _LIMIT in signal.summary
        assert f"tasks create {ticket.pk} --phase reviewing" in signal.summary

    def test_the_reported_ticket_waits_with_a_reason_instead_of_holding_intake(self) -> None:
        ticket = _started(384, state=Ticket.State.TESTED)
        _report_blocker(ticket)

        outcome = _outcome_of(ticket)

        assert outcome.kind == "waiting"
        assert outcome.action.startswith("none:")
        assert intake.started_work_holds_intake(_OVERLAY, 5) == ""

    def test_a_later_attempt_retires_the_blocker(self) -> None:
        ticket = _started(386, state=Ticket.State.TESTED)
        _report_blocker(ticket)
        assert len(_blockers()) == 1

        _failed(ticket, "reviewing", hours_ago=0, error=_DEFECT)

        assert _blockers() == []

    def test_running_the_lever_the_signal_names_queues_the_review_and_clears_the_signal(self) -> None:
        ticket = _started(385, state=Ticket.State.TESTED)
        _report_blocker(ticket)
        [signal] = _blockers()
        lever = re.search(r"tasks create (\d+) --phase (\w+)", signal.summary)
        assert lever is not None

        call_command(
            "tasks",
            "create",
            int(lever[1]),
            phase=lever[2],
            reason="the venue now reads the CI logs",
        )

        assert [task.phase for task in _pending(ticket)] == ["reviewing"]
        assert _blockers() == []


class TestAReviewNoHarnessCouldRunIsRetriedOnceAndNeverReplanned(TestCase):
    def test_a_no_harness_error_that_names_the_venue_limit_is_retried_once_then_parked(self) -> None:
        _retried_once_then_parked(_started(373, state=Ticket.State.TESTED), _NO_HARNESS)

    def test_a_review_with_no_harness_at_all_is_retried_once_then_parked_too(self) -> None:
        _retried_once_then_parked(_started(374, state=Ticket.State.TESTED), _NO_HARNESS_AT_ALL)
