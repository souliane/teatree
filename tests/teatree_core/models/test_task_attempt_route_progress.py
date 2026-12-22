"""Which candidates of a route already failed through their own fault, or had their read-only brief refused."""

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Session, Task, TaskAttempt
from tests.factories import planned_ticket

_LANDING = "landing_unverified: no new commit on feat-x — HEAD has not advanced past the base"
_CRASH = "Traceback (most recent call last):\n  File x.py\nRuntimeError: boom"
_PARKED = "limit_parked: subscription_session window"
_VENUE_LIMIT = "review_venue_limit: the test suite and CI logs cannot be read from this venue"


class TestFailedCandidates(TestCase):
    def setUp(self) -> None:
        ticket = planned_ticket()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))

    def _attempt(self, error: str, *, index: int | None = 0, skill: str = "code", exit_code: int = 0) -> TaskAttempt:
        return TaskAttempt.objects.create(
            task=self.task,
            ended_at=timezone.now(),
            exit_code=exit_code,
            error=error,
            route_candidate_index=index,
            route_source_skill=skill,
        )

    def test_a_refusal_and_a_crash_each_count_against_their_own_candidate(self) -> None:
        refusal = self._attempt(_LANDING, index=0)
        crash = self._attempt(_CRASH, index=1, exit_code=1)

        assert self.task.attempts.failed_route_candidates("code") == {0: refusal.pk, 1: crash.pk}

    def test_a_refused_resume_counts_against_its_route_candidate(self) -> None:
        refusal = self._attempt(
            "result_error: context_exhausted - the resumed conversation ended without taking a turn"
        )

        assert self.task.attempts.failed_route_candidates("code") == {0: refusal.pk}

    def test_the_latest_failure_of_a_candidate_names_the_attempt(self) -> None:
        self._attempt(_LANDING)
        latest = self._attempt(_LANDING)

        assert self.task.attempts.failed_route_candidates("code") == {0: latest.pk}

    def test_a_failure_that_no_other_candidate_would_fix_does_not_count(self) -> None:
        self._attempt("missing required evidence for phase 'coding': result must include one of [files_modified]")
        self._attempt("agent_abandoned: the agent failed the task without a reason", index=1)
        self._attempt("outage_death: API Error 529", index=2)

        assert self.task.attempts.failed_route_candidates("code") == {}

    def test_a_clean_attempt_and_an_unrouted_failure_do_not_count(self) -> None:
        self._attempt("")
        self._attempt(_LANDING, index=None)

        assert self.task.attempts.failed_route_candidates("code") == {}

    def test_another_skills_route_is_not_this_routes_progress(self) -> None:
        self._attempt(_LANDING, skill="debug")

        assert self.task.attempts.failed_route_candidates("code") == {}

    def test_a_park_resets_the_progress_made_before_it(self) -> None:
        self._attempt(_LANDING, index=0)
        self._attempt(_PARKED, index=None)
        after = self._attempt(_LANDING, index=1)

        assert self.task.attempts.failed_route_candidates("code") == {1: after.pk}


class TestVenueLimitedCandidates(TestCase):
    def setUp(self) -> None:
        ticket = planned_ticket()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))

    def _attempt(self, error: str, *, index: int | None = 0, skill: str = "code") -> None:
        TaskAttempt.objects.create(
            task=self.task, ended_at=timezone.now(), error=error, route_candidate_index=index, route_source_skill=skill
        )

    def test_a_venue_limit_names_its_candidate_and_its_reason(self) -> None:
        self._attempt(_VENUE_LIMIT, index=1)

        assert self.task.attempts.venue_limited_candidates("code") == {1: _VENUE_LIMIT}

    def test_other_failures_unrouted_attempts_and_other_skills_do_not_count(self) -> None:
        self._attempt(_LANDING)
        self._attempt(_VENUE_LIMIT, index=None)
        self._attempt(_VENUE_LIMIT, skill="debug")

        assert self.task.attempts.venue_limited_candidates("code") == {}

    def test_a_park_lets_the_limited_candidate_run_again(self) -> None:
        self._attempt(_VENUE_LIMIT, index=0)
        self._attempt(_PARKED, index=None)
        self._attempt(_VENUE_LIMIT, index=1)

        assert self.task.attempts.venue_limited_candidates("code") == {1: _VENUE_LIMIT}


class TestARunInterruptedFromOutsideIsNoCandidateFault(TestCase):
    def test_a_killed_run_leaves_its_candidate_eligible(self) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now(),
            exit_code=1,
            error="claude_agent_sdk._errors.ProcessError: Command failed with exit code -15 (exit code: -15)",
            route_candidate_index=1,
            route_source_skill="code",
        )

        assert task.attempts.failed_route_candidates("code") == {}
