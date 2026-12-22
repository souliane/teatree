"""A burst of refused admissions writes one saved-log line per lane class, reason and interval, and holds every row."""

import logging.config
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

from django.db.models.signals import post_save
from django.test import TestCase

from teatree.config import default_logging
from teatree.core.agent_admission import AgentAdmission
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX
from teatree.core.signals import _auto_enqueue_task
from teatree.utils import throttled_log
from tests._logging_state import logging_tree_restored

HELD_ROWS = 10
WALKS = 5
OCCUPANCY_REASONS = (
    "measured occupancy 16 at/over bound 16; holding: cpu.some",
    "measured occupancy 17 at/over bound 17; holding: cpu.some",
)
LANE_CLASSES = ("expensive", "cheap")


class _DenialBurstCase(TestCase):
    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.clock = types.SimpleNamespace(seconds=1_000.0)
        self._patch(patch.object(throttled_log, "time", types.SimpleNamespace(monotonic=lambda: self.clock.seconds)))
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self._patch(patch("teatree.paths.DATA_DIR", Path(data.name)))
        self.enterContext(logging_tree_restored())
        logging.config.dictConfig(default_logging("burst"))
        self.saved_log = Path(data.name) / "burst" / "logs"
        self.rows = [self._pending_row(Ticket.objects.create()) for _ in range(HELD_ROWS)]

    @staticmethod
    def _pending_row(ticket: Ticket) -> Task:
        session = Session.objects.create(ticket=ticket)
        return Task.objects.create(ticket=ticket, session=session, status=Task.Status.PENDING, phase="coding")

    def _patch(self, patcher: "patch[object]") -> None:
        patcher.start()
        self.addCleanup(patcher.stop)

    def walk(self, reason: str) -> None:
        verdict = AgentAdmission(
            expensive_denied=reason, cheap_denied=reason, review_denied=reason, retiring_denied=reason
        )
        verdict.log_denials()
        for row in self.rows:
            verdict.admit(row.pk, row.phase, at="walk")

    @staticmethod
    def admitting_verdict(*, seats_released: int) -> AgentAdmission:
        return AgentAdmission(
            expensive_denied=None,
            review_denied=None,
            retiring_denied=None,
            cheap_denied=None,
            seats_released=seats_released,
        )

    def saved_lines(self, announcement: str) -> list[str]:
        return [
            line
            for path in sorted(self.saved_log.glob("teatree-*.log"))
            for line in path.read_text().splitlines()
            if announcement in line
        ]

    def denied_lines(self) -> list[str]:
        return self.saved_lines("Governor DENIED")


class TestADenialBurstWritesOneLinePerLaneClassReasonAndInterval(_DenialBurstCase):
    def test_ten_held_rows_over_five_walks_write_one_line_per_lane_class(self) -> None:
        for walk in range(WALKS):
            self.walk(OCCUPANCY_REASONS[walk % 2])

        lines = self.denied_lines()
        lane_classes = [next(name for name in LANE_CLASSES if f"{name} work" in line) for line in lines]
        assert sorted(lane_classes) == sorted(LANE_CLASSES)

    def test_a_line_is_written_again_once_the_interval_has_passed(self) -> None:
        self.walk(OCCUPANCY_REASONS[0])
        self.clock.seconds += 301

        self.walk(OCCUPANCY_REASONS[0])

        assert len(self.denied_lines()) == 2 * len(LANE_CLASSES)

    def test_a_different_reason_is_its_own_line(self) -> None:
        self.walk(OCCUPANCY_REASONS[0])
        self.walk("weekly window spent")

        assert len(self.denied_lines()) == 2 * len(LANE_CLASSES)

    def test_released_seats_are_written_once_per_interval_whatever_their_count(self) -> None:
        for released in range(1, WALKS + 1):
            self.admitting_verdict(seats_released=released).log_denials()
        assert len(self.saved_lines("Cheap lanes released")) == 1

        self.clock.seconds += 301
        self.admitting_verdict(seats_released=1).log_denials()

        assert len(self.saved_lines("Cheap lanes released")) == 2

    def test_every_walk_still_records_the_hold_of_each_row_once(self) -> None:
        for _ in range(WALKS):
            self.walk(OCCUPANCY_REASONS[0])

        held = list(TaskAttempt.objects.order_by("task_id").values_list("task_id", "error"))
        expected_reason = OCCUPANCY_REASONS[0].split("; ", 1)[0]
        assert held == [(row.pk, f"{ADMISSION_HELD_PREFIX}{expected_reason}") for row in self.rows]
