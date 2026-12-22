import datetime as dt
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.modelkit.phases import BACKLOG_SWEEP_PHASE
from teatree.core.models import NEEDS_TRIAGE_LABEL, Loop, Session, Task, Ticket
from teatree.core.overlays.repo_ownership import CORE_OVERLAY_NAME
from teatree.loop.global_scanner_factories import _backlog_sweep_scanner
from teatree.loop.scanner_factories import _triage_assessor_scanner_for
from teatree.loop.scanners.base import Scanner
from teatree.loop.scanners.phase_cadence import PhaseCadence
from teatree.loop.scanners.triage_assessor import TRIAGE_ASSESSOR_PHASE
from teatree.loops.backlog_sweep.loop import MINI_LOOP, nudge_for_dream_gaps
from tests._declared_repos import BOT_ACTIONS, declare, entry

UMBRELLA = "https://gitlab.com/o/f/-/work_items/249"


@pytest.fixture(autouse=True)
def _factory_repository_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    own = entry("teatree", "souliane/teatree", actions=list(BOT_ACTIONS))
    declare(
        monkeypatch,
        [entry("factory", "example-org/factory", actions=["read", "write_issue", "comment", "sweep_issues"]), own],
        factory_repo="factory",
    )


class TestNudgeForDreamGaps(TestCase):
    def setUp(self) -> None:
        Ticket.objects.create(issue_url=UMBRELLA, extra={"dream_gap_pending": [{"gap_key": "3a9f11"}]})
        patcher = patch("teatree.loop.global_scanner_factories.dream_umbrella_url", return_value=UMBRELLA)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_admitted_sweep_loop_queues_a_sweep_for_the_pending_gaps(self) -> None:
        with patch("teatree.loops.enable_verdict.loop_admits", return_value=True):
            assert nudge_for_dream_gaps() is True
        assert Task.objects.filter(phase=BACKLOG_SWEEP_PHASE).count() == 1

    def test_a_switched_off_sweep_loop_is_never_nudged(self) -> None:
        with patch("teatree.loops.enable_verdict.loop_admits", return_value=False):
            assert nudge_for_dream_gaps() is False
        assert not Task.objects.filter(phase=BACKLOG_SWEEP_PHASE).exists()

    def test_a_failed_task_mint_is_not_reported_as_nudged(self) -> None:
        with (
            patch("teatree.loops.enable_verdict.loop_admits", return_value=True),
            patch.object(PhaseCadence, "queue_task", return_value=None),
        ):
            assert nudge_for_dream_gaps() is False
        assert not Task.objects.filter(phase=BACKLOG_SWEEP_PHASE).exists()

    def test_a_minted_sweep_waiting_for_admission_is_reported_as_nudged(self) -> None:
        queue_task = PhaseCadence.queue_task

        def queue_then_withhold_admission(cadence: PhaseCadence, **kwargs: str) -> Task | None:
            task = queue_task(cadence, **kwargs)
            Task.objects.filter(pk=task.pk).update(admitted_at=None)
            return task

        with (
            patch("teatree.loops.enable_verdict.loop_admits", return_value=True),
            patch.object(PhaseCadence, "queue_task", queue_then_withhold_admission),
            patch("teatree.loop.scanners.phase_cadence.pending_admission_reason", return_value="machine HALT"),
        ):
            assert nudge_for_dream_gaps() is True
        assert Task.objects.filter(phase=BACKLOG_SWEEP_PHASE, admitted_at__isnull=True).count() == 1


def _core_backend(host: CodeHostBackend | None = None) -> OverlayBackends:
    overlay = MagicMock()
    overlay.merge_candidate_repo_slugs.return_value = ("souliane/teatree",)
    overlay.get_followup_repos.return_value = []
    return OverlayBackends(
        name=CORE_OVERLAY_NAME,
        hosts=(host or MagicMock(spec=CodeHostBackend),),
        messaging=None,
        ready_labels=(),
        identities=("alice",),
        overlay=overlay,
    )


def _needs_triage_host() -> CodeHostBackend:
    host = MagicMock(spec=CodeHostBackend)
    host.forge = "gitlab"
    host.current_user.return_value = "alice"
    host.list_labeled_issues.return_value = [
        {"web_url": _TRIAGE_URL, "title": "open needs-triage issue", "labels": [NEEDS_TRIAGE_LABEL], "state": "open"}
    ]
    return host


_TRIAGE_URL = "https://github.com/souliane/teatree/issues/913"


class TestTheFoldedDutiesFireFromBacklogSweep(TestCase):
    def test_one_fire_builds_the_grouping_the_dead_issue_closing_and_the_triage(self) -> None:
        with (
            patch("teatree.loop.global_scanner_factories._active_overlay_anchor", return_value=CORE_OVERLAY_NAME),
            patch("teatree.loop.scanner_factories.core_owner_overlay", return_value=CORE_OVERLAY_NAME),
            patch("teatree.loop.scanner_factories._core_checkout_slug", return_value="souliane/teatree"),
        ):
            jobs = MINI_LOOP.build_jobs(backends=[_core_backend()])

        assert sorted(job.scanner.name for job in jobs) == ["backlog_sweep", "issue_disposition", "triage_assessor"]
        assert MINI_LOOP.periodic_phases == (BACKLOG_SWEEP_PHASE, TRIAGE_ASSESSOR_PHASE)


class TestAFireInsideTheRowsWindowQueuesNoSecondTask(TestCase):
    """A wake or a released retry re-fires the shared row; a duty whose task already ran this window waits."""

    def setUp(self) -> None:
        Loop.objects.update_or_create(
            name="backlog_sweep",
            defaults={"delay_seconds": 86400, "daily_at": None, "script": "src/teatree/loops/backlog_sweep/loop.py"},
        )
        patcher = patch.object(Ticket, "has_dispatchable_overlay", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _grouping() -> Scanner:
        with patch("teatree.loop.global_scanner_factories._active_overlay_anchor", return_value=CORE_OVERLAY_NAME):
            scanner = _backlog_sweep_scanner()
        assert scanner is not None
        return scanner

    @staticmethod
    def _triage() -> Scanner:
        scanner = _triage_assessor_scanner_for(_core_backend(_needs_triage_host()))
        assert scanner is not None
        return scanner

    @staticmethod
    def _finish(phase: str, *, hours_ago: int = 0) -> None:
        Task.objects.filter(phase=phase).update(status=Task.Status.COMPLETED)
        Session.objects.filter(tasks__phase=phase).update(started_at=timezone.now() - dt.timedelta(hours=hours_ago))

    def test_both_task_duties_wait_one_hour_under_the_rows_cadence(self) -> None:
        assert self._grouping().cadence_hours == 23
        assert self._triage().cadence_hours == 23

    def test_a_refire_after_the_grouping_task_finished_queues_no_second_grouping(self) -> None:
        scanner = self._grouping()
        scanner.scan()
        self._finish(BACKLOG_SWEEP_PHASE)

        signals = scanner.scan()

        assert Task.objects.filter(phase=BACKLOG_SWEEP_PHASE).count() == 1
        assert [signal.payload["reason"] for signal in signals] == ["cadence has not elapsed"]

    def test_a_refire_after_the_triage_task_finished_queues_no_second_triage(self) -> None:
        scanner = self._triage()
        scanner.scan()
        self._finish(TRIAGE_ASSESSOR_PHASE)

        scanner.scan()

        assert Task.objects.filter(phase=TRIAGE_ASSESSOR_PHASE).count() == 1

    def test_the_next_slot_queues_the_next_grouping_and_triage(self) -> None:
        grouping, triage = self._grouping(), self._triage()
        grouping.scan()
        triage.scan()
        self._finish(BACKLOG_SWEEP_PHASE, hours_ago=24)
        self._finish(TRIAGE_ASSESSOR_PHASE, hours_ago=24)

        grouping.scan()
        triage.scan()

        assert Task.objects.filter(phase=BACKLOG_SWEEP_PHASE).count() == 2
        assert Task.objects.filter(phase=TRIAGE_ASSESSOR_PHASE).count() == 2
