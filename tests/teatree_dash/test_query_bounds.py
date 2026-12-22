"""Each dashboard panel's query count must NOT scale with row count.

The acceptance bar: a panel's query count is bounded by a fixed upper limit
independent of how many tickets / tasks / attempts it renders. Each test compares
two POPULATED sizes (a degenerate empty set short-circuits ``pk__in=[]`` queries
and would understate the count) and asserts the plan is flat, plus pins a fixed
upper bound so a future N+1 regression turns it red.
"""

import uuid

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from teatree.core.models import Loop, Mode, Task
from teatree.core.models.ticket import Ticket
from teatree.dash.health_bands import build_health_view
from teatree.dash.preset_editor import build_preset_editor
from teatree.dash.selectors import BOARD_PAGE_SIZE, build_kanban_columns
from tests._admission_walk import tasks_saved_without_admission_walk
from tests.factories import TaskAttemptFactory, TaskFactory, TicketFactory

State = Ticket.State

#: Seeded past one page, so the plan includes the one slice query a paged column costs.
_BOARD_MAX_QUERIES = 14
#: The health panel resolves the operating mode twice when nothing memoizes it — once for
#: its own band, once inside the effective-verdict read behind the starvation axis — and
#: each resolve now reads BOTH sides of the live-presence flip, because membership is the
#: closure over them and knowing both sides costs one mode lookup. The SERVED page pays
#: neither: ``cached_per_request`` under the dash middleware's request scope collapses the
#: resolves to one, and its pinned plan is two queries CHEAPER than before. This
#: builder is called bare, which is the un-memoized worst case the bound exists to cap.
#: It includes one settings read per resolve — the presence-upgrade target is no longer
#: decided from a boolean already on the row — so that worst case is +2.
#: Flatness across row count — the property this file actually asserts — is unaffected.
_HEALTH_MAX_QUERIES = 36
_PRESETS_MAX_QUERIES = 14


def _seed_board(n: int) -> None:
    with tasks_saved_without_admission_walk():
        for _ in range(n):
            ticket = TicketFactory(state=State.WORK_STARTED)
            TaskAttemptFactory(task=TaskFactory(ticket=ticket))


class BoardQueryBoundTestCase(TestCase):
    def test_board_query_count_is_flat_across_ticket_count(self) -> None:
        _seed_board(BOARD_PAGE_SIZE + 5)
        with CaptureQueriesContext(connection) as few:
            build_kanban_columns()
        _seed_board(4 * BOARD_PAGE_SIZE)
        with CaptureQueriesContext(connection) as many:
            build_kanban_columns()

        assert len(few) == len(many), f"board query plan scales with rows: {len(few)} -> {len(many)}"
        assert len(many) <= _BOARD_MAX_QUERIES, f"board over the {_BOARD_MAX_QUERIES}-query bound: {len(many)}"


# 55.1s recorded under the shard lane's 12-way contention; 180 is the ceiling that lane enforces.
@pytest.mark.timeout(180)
class HealthQueryBoundTestCase(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.addCleanup(cache.clear)

    def _seed_attempts(self, n: int, task: Task) -> None:
        for _ in range(n):
            TaskAttemptFactory(task=task, model="claude")

    def test_health_view_query_count_is_flat_across_attempt_count(self) -> None:
        task = TaskFactory(ticket=TicketFactory(state=State.WORK_STARTED))
        self._seed_attempts(20, task)
        cache.clear()
        with CaptureQueriesContext(connection) as few:
            build_health_view()

        self._seed_attempts(40, task)
        cache.clear()
        with CaptureQueriesContext(connection) as many:
            build_health_view()

        assert len(few) == len(many), f"health query plan scales with rows: {len(few)} -> {len(many)}"
        assert len(many) <= _HEALTH_MAX_QUERIES, f"health over the {_HEALTH_MAX_QUERIES}-query bound: {len(many)}"


class PresetEditorQueryBoundTestCase(TestCase):
    """The preset editor's plan must not scale with the number of presets.

    ``preset_referrers`` reads the manual override, every schedule slot, and three
    preset-name settings. Called once per preset, that is a per-preset multiplier on a
    page that renders exactly one preset's card.
    """

    @staticmethod
    def _seed_presets(n: int) -> None:
        for _ in range(n):
            Mode.objects.create(name=f"preset-{uuid.uuid4().hex[:8]}", entries={})

    def test_preset_editor_query_count_is_flat_across_preset_count(self) -> None:
        Loop.objects.create(name="demo-loop", delay_seconds=60, script="run.py")
        self._seed_presets(3)
        with CaptureQueriesContext(connection) as few:
            build_preset_editor()

        self._seed_presets(22)
        with CaptureQueriesContext(connection) as many:
            build_preset_editor()

        assert len(few) == len(many), f"preset editor query plan scales with presets: {len(few)} -> {len(many)}"
        assert len(many) <= _PRESETS_MAX_QUERIES, f"preset editor over its query bound: {len(many)}"
