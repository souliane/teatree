"""A failed read after recovery still spends the bounded retry."""

import datetime as dt
from collections.abc import Callable
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Ticket
from teatree.started_tickets import dispatch, sweep, verdict
from teatree.started_tickets.verdict import Context, Verdict
from tests.teatree_started_tickets.test_started_tickets import _exhausted, _outcome_of, _pending, _scanner, _started


@pytest.mark.usefixtures("on_the_built_in_overlay")
class TestOwedDispatch(TestCase):
    def test_two_unreadable_follow_up_reads_park_the_step_and_release_intake(self) -> None:
        ticket = _started(45)
        refused = verdict.Unclassifiable.of(ticket, RuntimeError("the follow-up read failed"))
        follow_up = iter((False, True, False, True))

        def recheck(candidate: Ticket, ctx: Context) -> Verdict | verdict.Unclassifiable | None:
            return refused if next(follow_up) else verdict.classify(candidate, ctx)

        with (
            patch.object(sweep, "_dispatch", return_value="none: no task queued"),
            patch.object(dispatch, "classify_or_skip", side_effect=recheck),
        ):
            assert _exhausted(_scanner(limit=1))
            _outcome_of(ticket)
            assert _exhausted(_scanner(limit=1))
            _outcome_of(ticket)

        assert not _exhausted(_scanner(limit=1))
        ticket.refresh_from_db()
        wait = ticket.active_wait()
        assert wait is not None
        assert "the follow-up read failed" in wait["reason"]
        assert not ticket.tasks.exists()

    def test_two_failed_follow_up_context_reads_release_intake_and_the_step_runs_once_the_read_recovers(self) -> None:
        reads = iter((True, False, True, False))

        def build() -> Context:
            if next(reads):
                return Context.build()
            msg = "the follow-up context read failed"
            raise RuntimeError(msg)

        self.assert_parked_then_run(_started(46), build, "the follow-up context read failed", queues_nothing=True)

    def test_two_failed_context_reads_before_the_step_release_intake_and_the_step_runs_once_the_read_recovers(
        self,
    ) -> None:
        refused = Mock(side_effect=RuntimeError("the context read failed"))

        self.assert_parked_then_run(_started(47), refused, "the context read failed")

    def assert_parked_then_run(
        self, ticket: Ticket, build: Callable[[], Context], reason: str, *, queues_nothing: bool = False
    ) -> None:
        nothing_queued = patch.object(sweep, "_dispatch", return_value="none: no task queued")
        with (
            nothing_queued if queues_nothing else nullcontext(),
            patch.object(dispatch, "Context", SimpleNamespace(build=build)),
        ):
            assert _exhausted(_scanner(limit=1))
            _outcome_of(ticket)
            assert _exhausted(_scanner(limit=1))
            _outcome_of(ticket)

        assert not _exhausted(_scanner(limit=1))
        ticket.refresh_from_db()
        wait = ticket.active_wait()
        assert wait is not None
        assert reason in wait["reason"]
        with patch.object(timezone, "now", return_value=dt.datetime.fromisoformat(wait["until"])):
            _outcome_of(ticket)
        assert [task.phase for task in _pending(ticket)] == ["planning"]
