"""The recovery prelude walks the started tickets a slice per tick and resumes where the last slice stopped."""

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop import tick_budget
from teatree.loop.tick_recovery import RECOVERY_STEP_SECONDS, _reap_stale_task_claims
from teatree.paths import data_dir_root
from teatree.started_tickets import halts
from teatree.started_tickets import settle as settle_module
from teatree.started_tickets import sweep as sweep_module
from teatree.started_tickets import verdict as verdict_module
from teatree.started_tickets.shipping_hold import CHECK_EVERY
from teatree.started_tickets.verdict import Context, Verdict
from teatree.started_tickets.workspace import Workspace
from tests.teatree_started_tickets.test_started_tickets import _pending, _started

_TICKETS = 6


class _Clock:
    """Each classification of a ticket takes a fixed share of the slice the sweep may spend on reading tickets."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def own_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))


@pytest.mark.usefixtures("own_data_dir")
class TestABoundedPreludeResumesWhereItStopped(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tickets = [_started(700 + number, idle_hours=48 + number) for number in range(_TICKETS)]
        self.clock = _Clock()
        real = verdict_module.classify

        def slow_classify(ticket: Ticket, ctx: Context) -> Verdict | None:
            self.clock.now += sweep_module.READING_SECONDS / 2.5
            return real(ticket, ctx)

        for patcher in (
            patch.object(verdict_module, "classify", side_effect=slow_classify),
            patch.object(tick_budget, "time", SimpleNamespace(time=self.clock, monotonic=self.clock)),
            patch.dict("os.environ", {tick_budget.TICK_BUDGET_ENV: f"{self.clock.now + 10_000:.3f}"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _tick(self) -> set[int]:
        (data_dir_root() / "recovery-prelude.stamp").unlink(missing_ok=True)
        _reap_stale_task_claims()
        return {ticket.pk for ticket in self.tickets if _pending(ticket)}

    def test_one_tick_acts_on_a_slice_and_later_ticks_reach_every_ticket_once(self) -> None:
        first = self._tick()
        assert 0 < len(first) < _TICKETS

        reached = [first]
        for _ in range(_TICKETS):
            reached.append(self._tick())
            if len(reached[-1]) == _TICKETS:
                break

        assert reached[-1] == {ticket.pk for ticket in self.tickets}
        assert all(len(_pending(ticket)) == 1 for ticket in self.tickets)


_OWNER_QUESTIONS = 8


@pytest.mark.usefixtures("own_data_dir")
class TestTheWalkActsBeforeTheSlowReadsAroundIt(TestCase):
    """Live shape: each owner question re-read every core halt, and one workspace scan outlasted the pass."""

    def setUp(self) -> None:
        super().setUp()
        self.tickets = [_started(800 + number, idle_hours=48 + number) for number in range(3)]
        for number in range(_OWNER_QUESTIONS):
            DeferredQuestion.record(f"Which design should question {number} take?")
        DeferredQuestion.objects.update(audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        self.clock = _Clock()
        self.core_halt_reads = 0
        real_halts, real_scan = halts.core_halt_questions, Workspace.scan

        def slow_core_halts() -> list[tuple[DeferredQuestion, tuple[int, ...]]]:
            self.core_halt_reads += 1
            self.clock.now += RECOVERY_STEP_SECONDS / _OWNER_QUESTIONS
            return real_halts()

        def slow_scan(overlay: str, ticket_number: str = "") -> Workspace:
            self.clock.now += 2 * RECOVERY_STEP_SECONDS
            return real_scan(overlay, ticket_number)

        for patcher in (
            patch.object(halts, "core_halt_questions", side_effect=slow_core_halts),
            patch.object(Workspace, "scan", side_effect=slow_scan),
            patch.object(tick_budget, "time", SimpleNamespace(time=self.clock, monotonic=self.clock)),
            patch.dict("os.environ", {tick_budget.TICK_BUDGET_ENV: f"{self.clock.now + 10_000:.3f}"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_one_tick_schedules_every_due_ticket(self) -> None:
        _reap_stale_task_claims()

        assert all(len(_pending(ticket)) == 1 for ticket in self.tickets)

    def test_the_walk_reads_the_core_halts_once_whatever_the_owner_questions(self) -> None:
        Context.build()

        assert self.core_halt_reads == 1


@pytest.mark.usefixtures("own_data_dir")
class TestASettlerTheWalkStarvesRunsFirstOnceOverdue(TestCase):
    """A walk that spends every pass would otherwise leave held and rowless tickets unregistered for good."""

    def setUp(self) -> None:
        super().setUp()
        self.tickets = [_started(900 + number, idle_hours=48 + number) for number in range(3)]
        self.clock = _Clock()
        self.scans = 0
        real_classify, real_scan = verdict_module.classify, Workspace.scan

        def slow_classify(ticket: Ticket, ctx: Context) -> Verdict | None:
            self.clock.now += RECOVERY_STEP_SECONDS
            return real_classify(ticket, ctx)

        def counted_scan(overlay: str, ticket_number: str = "") -> Workspace:
            self.scans += 1
            return real_scan(overlay, ticket_number)

        for patcher in (
            patch.object(verdict_module, "classify", side_effect=slow_classify),
            patch.object(Workspace, "scan", side_effect=counted_scan),
            patch.object(tick_budget, "time", SimpleNamespace(time=self.clock, monotonic=self.clock)),
            patch.dict("os.environ", {tick_budget.TICK_BUDGET_ENV: f"{self.clock.now + 10_000:.3f}"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _last_full_settle(self, ago: dt.timedelta) -> None:
        stamp = data_dir_root() / "started-ticket-settler.last-run"
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text((timezone.now() - ago).isoformat(), encoding="utf-8")

    def test_a_recent_settler_waits_behind_a_walk_that_spends_the_pass(self) -> None:
        self._last_full_settle(dt.timedelta(minutes=1))

        _reap_stale_task_claims()

        assert self.scans == 0

    def test_an_overdue_settler_runs_before_the_walk(self) -> None:
        self._last_full_settle(CHECK_EVERY)

        _reap_stale_task_claims()

        assert self.scans == 1


@pytest.mark.usefixtures("own_data_dir")
class TestAnOverdueSettlerThatFailsCostsTheWalkOneTick(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tickets = [_started(950 + number, idle_hours=48 + number) for number in range(3)]
        stamp = data_dir_root() / "started-ticket-settler.last-run"
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text((timezone.now() - CHECK_EVERY).isoformat(), encoding="utf-8")

    def _tick(self) -> None:
        (data_dir_root() / "recovery-prelude.stamp").unlink(missing_ok=True)
        _reap_stale_task_claims()

    def test_a_settler_that_keeps_failing_still_lets_the_next_tick_walk(self) -> None:
        with (
            patch.object(
                settle_module, "held_tickets", side_effect=DatabaseError("canceling statement due to lock timeout")
            ),
            self.assertLogs("teatree.loop.tick_recovery", "ERROR"),
        ):
            self._tick()
            assert not any(_pending(ticket) for ticket in self.tickets)

            self._tick()

        assert all(len(_pending(ticket)) == 1 for ticket in self.tickets)
