import itertools
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import DeferredQuestion, SelfImproveFiring, Session, Task, Ticket
from teatree.loop.self_improve.budget import BudgetVerdict
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport
from teatree.loop.self_improve.detectors.lifecycle_incident import LifecycleIncidentDetector
from teatree.loop.self_improve.persistence import record_firing
from teatree.loop.self_improve.schedule import DeliveryRoutes, Tier, run_tier

OVERLAY = "t3-teatree"
UNNAMED_CAUSE = "architectural_review_skill 'ac-reviewing-codebase' resolves to no SKILL.md"

_issue_numbers = itertools.count(1)


def _ticket(*, extra: dict | None = None) -> Ticket:
    number = next(_issue_numbers)
    return Ticket.objects.create(
        issue_url=f"https://gitlab.com/example-group/tooling/example-factory/-/work_items/{number}",
        overlay=OVERLAY,
        extra=extra or {},
    )


def _task(ticket: Ticket, *, phase: str, status: str = Task.Status.PENDING) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="coder")
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)


def _failed(ticket: Ticket, *, phase: str = "testing") -> Task:
    task = _task(ticket, phase=phase)
    task.fail(reason=UNNAMED_CAUSE, by_holder=True)
    return task


def _completed(ticket: Ticket, *, phase: str = "testing") -> Task:
    return _task(ticket, phase=phase, status=Task.Status.COMPLETED)


def _detector(tmp_path: Path) -> LifecycleIncidentDetector:
    return LifecycleIncidentDetector(overlay_name=OVERLAY, directory=tmp_path)


def _reports(kind: str, tmp_path: Path) -> list[DetectorReport]:
    return [report for report in _detector(tmp_path).detect() if report.payload["kind"] == kind]


@pytest.mark.django_db
class TestAFailureASuccessorRecoveredIsNotAnIncident:
    def test_three_failures_recovered_by_a_later_completed_task_of_the_same_phase_report_nothing(
        self, tmp_path: Path
    ) -> None:
        ticket = _ticket()
        for _ in range(3):
            _failed(ticket)
        _completed(ticket)

        assert _reports("task_failed", tmp_path) == []

    @pytest.mark.parametrize(
        "arrange",
        [
            pytest.param(lambda ticket: None, id="no-successor"),
            pytest.param(lambda ticket: _completed(ticket, phase="coding"), id="successor-of-another-phase"),
            pytest.param(lambda ticket: _completed(_ticket()), id="successor-on-another-ticket"),
        ],
    )
    def test_a_failure_nothing_recovered_still_reports(
        self, arrange: Callable[[Ticket], object], tmp_path: Path
    ) -> None:
        ticket = _ticket()
        _failed(ticket)
        arrange(ticket)

        [report] = _reports("task_failed", tmp_path)

        assert (report.payload["count"], report.requested_rung) == (1, ActionRung.SLACK)
        assert report.payload["cause"] == FailureKind.UNCLASSIFIED

    def test_a_completed_task_created_before_the_failures_is_not_a_recovery(self, tmp_path: Path) -> None:
        ticket = _ticket()
        _completed(ticket)
        _failed(ticket)

        [report] = _reports("task_failed", tmp_path)

        assert (report.payload["count"], report.requested_rung) == (1, ActionRung.SLACK)

    def test_a_pending_task_in_another_spelling_of_the_phase_is_a_retry_not_an_incident(self, tmp_path: Path) -> None:
        ticket = _ticket()
        _failed(ticket)
        _task(ticket, phase="test")

        assert _reports("task_failed", tmp_path) == []

    @pytest.mark.parametrize(("failed_phase", "completed_phase"), [("test", "testing"), ("testing", "test")])
    def test_a_successor_in_another_spelling_of_the_same_phase_is_a_recovery(
        self, failed_phase: str, completed_phase: str, tmp_path: Path
    ) -> None:
        ticket = _ticket()
        _failed(ticket, phase=failed_phase)
        _completed(ticket, phase=completed_phase)

        assert _reports("task_failed", tmp_path) == []

    @pytest.mark.parametrize(("before", "after"), [("test", "testing"), ("testing", "test")])
    def test_the_latest_completed_task_wins_across_the_spellings_of_one_phase(
        self, before: str, after: str, tmp_path: Path
    ) -> None:
        ticket = _ticket()
        _completed(ticket, phase=before)
        _failed(ticket)
        _completed(ticket, phase=after)

        assert _reports("task_failed", tmp_path) == []

    def test_only_the_recovered_failures_leave_the_report(self, tmp_path: Path) -> None:
        recovered, still_failing = _ticket(), _ticket()
        _failed(recovered)
        other_phase = _failed(recovered, phase="coding")
        _completed(recovered)
        unmatched = _failed(still_failing)
        _completed(still_failing, phase="coding")

        [report] = _reports("task_failed", tmp_path)

        assert (report.payload["count"], report.payload["ids"]) == (2, sorted([other_phase.pk, unmatched.pk]))

    def test_a_failed_repair_task_recovered_by_a_later_completed_one_is_not_reported(self, tmp_path: Path) -> None:
        repair = _ticket(extra={"source": "self_improve"})
        _failed(repair)
        _completed(repair)

        assert _reports("repair_task_failed", tmp_path) == []

    def test_a_failed_repair_task_nothing_recovered_stays_reported(self, tmp_path: Path) -> None:
        _failed(_ticket(extra={"source": "self_improve"}))

        assert len(_reports("repair_task_failed", tmp_path)) == 1

    def test_a_successor_that_parked_a_pending_owner_question_still_recovers_the_failure(self, tmp_path: Path) -> None:
        ticket = _ticket()
        _failed(ticket)
        successor = _completed(ticket)
        DeferredQuestion.record("Which option?", session_id="owner-wait", parked_task=successor)

        assert _reports("task_failed", tmp_path) == []

    def test_failed_attempts_of_tasks_that_later_recovered_still_report_a_burst(self, tmp_path: Path) -> None:
        now = timezone.now()
        ticket = _ticket()
        failed = [_failed(ticket) for _ in range(3)]
        _completed(ticket)
        rows = [
            {
                "epoch": int(now.timestamp()),
                "kind": "attempt.finished",
                "entity_id": task.pk,
                "ticket_id": ticket.pk,
                "task_id": task.pk,
                "cause": FailureKind.HARNESS_CRASH,
            }
            for task in failed
        ]
        (tmp_path / f"lifecycle-{now.date().isoformat()}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows)
        )
        reports = LifecycleIncidentDetector(overlay_name=OVERLAY, directory=tmp_path, now=lambda: now).detect()

        kinds = {report.payload["kind"] for report in reports}

        assert kinds == {"attempt_failure_burst"}


@pytest.mark.django_db
class TestTheFiringOfARecoveredIncidentResolves:
    @staticmethod
    def _open_firing_of_one_failure(tmp_path: Path) -> tuple[SelfImproveFiring, Ticket]:
        ticket = _ticket()
        _failed(ticket)
        [report] = _reports("task_failed", tmp_path)
        return record_firing(report, action=ActionRung.STATUSLINE), ticket

    @staticmethod
    def _scan(tmp_path: Path) -> None:
        run_tier(
            Tier.CHEAP,
            detectors=[_detector(tmp_path)],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name=OVERLAY),
        )

    def test_the_scan_closes_it_once_a_later_completed_task_recovers_every_failure(self, tmp_path: Path) -> None:
        firing, ticket = self._open_firing_of_one_failure(tmp_path)
        _completed(ticket)

        self._scan(tmp_path)

        firing.refresh_from_db()
        assert firing.resolved_at is not None

    def test_the_scan_opens_a_repair_ticket_for_a_failure_nothing_recovered(self, tmp_path: Path) -> None:
        _failed(_ticket())

        self._scan(tmp_path)

        assert Ticket.objects.filter(extra__source="self_improve").count() == 1

    def test_the_scan_keeps_it_open_while_a_failure_is_unrecovered(self, tmp_path: Path) -> None:
        firing, _ = self._open_firing_of_one_failure(tmp_path)

        self._scan(tmp_path)

        firing.refresh_from_db()
        assert firing.resolved_at is None

    def test_the_scan_keeps_it_open_with_only_the_unrecovered_ids_while_one_member_recovers(
        self, tmp_path: Path
    ) -> None:
        ticket = _ticket()
        _failed(ticket, phase="coding")
        unrecovered = _failed(ticket)
        [report] = _reports("task_failed", tmp_path)
        firing = record_firing(report, action=ActionRung.STATUSLINE)
        _completed(ticket, phase="coding")

        self._scan(tmp_path)

        firing.refresh_from_db()
        assert (firing.resolved_at, firing.payload["ids"]) == (None, [unrecovered.pk])
