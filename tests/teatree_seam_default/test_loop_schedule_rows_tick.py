"""A loop tick leaves every loop's schedule row at not_started and queues only that loop's own phase on it."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.modelkit.phases import (
    ARCHITECTURAL_REVIEW_PHASE,
    BACKLOG_SWEEP_PHASE,
    DOGFOOD_SMOKE_PHASE,
    EVALS_PHASE,
    SCANNING_NEWS_PHASE,
)
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.ticket_start_record import StartSource, approve_start
from teatree.core.models.transition import TicketTransition
from teatree.loop.scanners.architectural_review import ArchitecturalReviewScanner
from teatree.loop.scanners.backlog_sweep import BacklogSweepScanner
from teatree.loop.scanners.base import Scanner
from teatree.loop.scanners.evals import EvalsScanner
from teatree.loop.scanners.provision_smoke import ProvisionSmokeScanner
from teatree.loop.scanners.scanning_news import ScanningNewsScanner
from teatree.loop.scanners.triage_assessor import TRIAGE_ASSESSOR_PHASE, TriageAssessorScanner
from teatree.loop.tick import TickRequest, run_tick
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.token_report import EvalReserveDecision
from teatree.types import RawAPIDict

pytestmark = pytest.mark.usefixtures("healthy_measured_host")

WEDNESDAY_MORNING = datetime(2026, 11, 25, 9, tzinfo=UTC)
NO_TASK_ON_ITS_ROW = {
    LoopAnchorScheme.STATUS_PAGE: "no scanner ships for it in this tree",
    LoopAnchorScheme.WEEKLY_POST: "no scanner ships for it in this tree",
}


@dataclass(slots=True)
class _NeedsTriageHost:
    def current_user(self) -> str:
        return "operator"

    def list_labeled_issues(self, *, label: str, repo_slugs: tuple[str, ...]) -> list[RawAPIDict]:
        _ = repo_slugs
        return [
            {"web_url": "https://gitlab.com/team/repo/-/issues/9", "title": "Do it", "state": "open", "labels": [label]}
        ]


@dataclass(frozen=True, slots=True)
class LoopCase:
    row_key: str
    phase: str
    scanner: Callable[[Path], Scanner]


LOOPS = {
    LoopAnchorScheme.ARCHITECTURAL_REVIEW: LoopCase(
        FACTORY_OVERLAY, ARCHITECTURAL_REVIEW_PHASE, lambda _: ArchitecturalReviewScanner(overlay_name=FACTORY_OVERLAY)
    ),
    LoopAnchorScheme.BACKLOG_SWEEP: LoopCase(
        FACTORY_OVERLAY, BACKLOG_SWEEP_PHASE, lambda _: BacklogSweepScanner(overlay_name=FACTORY_OVERLAY)
    ),
    LoopAnchorScheme.DOGFOOD_SMOKE: LoopCase(
        FACTORY_OVERLAY,
        DOGFOOD_SMOKE_PHASE,
        lambda _: ProvisionSmokeScanner(overlay_name=FACTORY_OVERLAY, skill="dogfood-smoke"),
    ),
    LoopAnchorScheme.EVAL_LOCAL: LoopCase(
        FACTORY_OVERLAY,
        EVALS_PHASE,
        lambda _: EvalsScanner(
            overlay_name=FACTORY_OVERLAY,
            paid_route_open=lambda: False,
            reserve_met=lambda: EvalReserveDecision(met=True),
        ),
    ),
    LoopAnchorScheme.SCANNING_NEWS: LoopCase(
        FACTORY_OVERLAY, SCANNING_NEWS_PHASE, lambda _: ScanningNewsScanner(overlay_name=FACTORY_OVERLAY)
    ),
    LoopAnchorScheme.TRIAGE_ASSESSOR: LoopCase(
        FACTORY_OVERLAY,
        TRIAGE_ASSESSOR_PHASE,
        lambda _: TriageAssessorScanner(
            host=_NeedsTriageHost(), overlay_name=FACTORY_OVERLAY, repo_slugs=("team/repo",)
        ),
    ),
}


def test_every_registered_loop_scheme_has_a_scanner_case_or_a_reason_it_queues_no_task() -> None:
    assert set(LOOPS) | set(NO_TASK_ON_ITS_ROW) == set(LoopAnchorScheme)
    assert not set(LOOPS) & set(NO_TASK_ON_ITS_ROW)


class TestLoopScheduleRowsTick:
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("scheme", LOOPS)
    def test_a_tick_queues_the_loops_own_phase_on_its_row_and_nothing_else(
        self, scheme: LoopAnchorScheme, tmp_path: Path
    ) -> None:
        loop = LOOPS[scheme]
        scanner = loop.scanner(tmp_path)
        row = Ticket.objects.create(
            overlay=FACTORY_OVERLAY,
            role=Ticket.Role.AUTHOR,
            issue_url=scheme.url(loop.row_key),
            state=Ticket.State.NOT_STARTED,
        )
        approve_start(row, by="admin", source=StartSource.CARD)
        legacy_planning = Task.objects.create(
            ticket=row,
            session=Session.objects.create(ticket=row, agent_id="planner"),
            phase="planning",
            status=Task.Status.COMPLETED,
        )

        run_tick(TickRequest(scanners=[scanner]), statusline_path=tmp_path / "statusline.txt")

        row.refresh_from_db()
        queued = Task.objects.filter(ticket=row).exclude(pk=legacy_planning.pk)
        assert row.state == Ticket.State.NOT_STARTED
        assert not TicketTransition.objects.filter(ticket=row).exists()
        assert not DeferredQuestion.objects.exists()
        assert [(task.phase, task.status) for task in queued] == [(loop.phase, Task.Status.PENDING)]
