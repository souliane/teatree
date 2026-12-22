"""The factory's figures: built once on the worker, published as one row, read back as the same flat JSON everywhere."""

import datetime as dt
import math

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.admission.headless_status import HeadlessAdmissionJson
from teatree.core.factory.live_sessions import STALE_AFTER_SECONDS
from teatree.core.factory_figures import FactoryFiguresJson, build_factory_figures, read_factory_figures
from teatree.core.models import FactoryFigures, Task
from tests.factories import TaskFactory

GIB = 1024**3
NOW = 1_700_000_000.0


def _metric(value: float | None, *, age: float | None = 2.0, source: str = "/proc/x") -> dict[str, float | str | None]:
    return {"value": value, "source": source, "age": age, "scope": "host:abc", "danger": None}


def _inputs(**overrides: dict[str, float | str | None]) -> dict[str, dict[str, float | str | None]]:
    base = {
        "memory.total": _metric(64.0),
        "memory.available": _metric(40.0),
        "disk.total": _metric(500 * GIB),
        "disk.available": _metric(300 * GIB),
        "load": _metric(1.234),
        "cores": _metric(8),
    }
    return {**base, **{name.replace("__", "."): reading for name, reading in overrides.items()}}


def _status(inputs: dict[str, dict[str, float | str | None]], *, holding: str = "") -> HeadlessAdmissionJson:
    return HeadlessAdmissionJson(
        ceiling=6,
        bound=9,
        occupied=4,
        work_occupied=4,
        loop_occupied=0,
        loop_places=8,
        coordinator_occupied=0,
        coordinator_places=1,
        reason="measured headroom",
        inputs=inputs,
        token_pressure=0.0,
        token_reason="",
        rank="",
        reserved_seats=1,
        holding=holding,
    )


def _build(inputs: dict[str, dict[str, float | str | None]], *, queued: int = 3) -> FactoryFiguresJson:
    return build_factory_figures(_status(inputs), queued, now=NOW, worker="worker-0")


def test_the_seats_the_queue_and_the_hold_are_the_admission_s_own() -> None:
    figures = build_factory_figures(_status(_inputs(), holding="memory peril"), 7, now=NOW, worker="worker-0")

    assert (figures["seats_busy"], figures["seats_total"], figures["seats_bound"]) == (4, 6, 9)
    assert (figures["queued"], figures["holding"], figures["worker"]) == (7, "memory peril", "worker-0")
    assert figures["unread"] == {}


def test_the_cgroup_memory_that_binds_the_worker_is_shown_and_named() -> None:
    figures = _build(_inputs(cgroup__memory__total=_metric(24.0), cgroup__memory__available=_metric(10.0)))

    assert (figures["memory_used_gib"], figures["memory_total_gib"], figures["memory_source"]) == (14.0, 24.0, "cgroup")


def test_the_host_memory_is_shown_and_named_when_no_cgroup_limit_is_measured() -> None:
    figures = _build(_inputs())

    assert (figures["memory_used_gib"], figures["memory_total_gib"], figures["memory_source"]) == (24.0, 64.0, "host")


def test_the_volume_with_less_space_left_is_the_disk_shown() -> None:
    figures = _build(
        _inputs(disk__data__total=_metric(200 * GIB), disk__data__available=_metric(20 * GIB)),
    )

    assert (figures["disk_used_gib"], figures["disk_total_gib"], figures["disk_source"]) == (180.0, 200.0, "data")


def test_the_workspace_volume_is_shown_when_it_has_less_space_left() -> None:
    figures = _build(_inputs(disk__data__total=_metric(900 * GIB), disk__data__available=_metric(800 * GIB)))

    assert (figures["disk_used_gib"], figures["disk_total_gib"], figures["disk_source"]) == (200.0, 500.0, "workspace")


def test_load_and_cores_are_rounded_to_one_decimal() -> None:
    figures = _build(_inputs())

    assert (figures["load"], figures["cores"]) == (1.2, 8)


@pytest.mark.parametrize(
    "unreadable",
    [
        pytest.param(_metric(None), id="no value"),
        pytest.param(_metric(0.0, source="unavailable"), id="unavailable"),
        pytest.param(_metric(math.nan, source="/proc"), id="not a number"),
    ],
)
@pytest.mark.parametrize(
    ("input_name", "figure_keys", "group"),
    [
        ("memory.total", ("memory_used_gib", "memory_total_gib", "memory_source"), "memory"),
        ("disk.available", ("disk_used_gib", "disk_total_gib", "disk_source"), "disk"),
        ("load", ("load",), "load"),
        ("cores", ("cores",), "cores"),
    ],
)
def test_an_input_that_cannot_be_read_is_null_with_a_reason_and_never_zero(
    unreadable: dict[str, float | str | None], input_name: str, figure_keys: tuple[str, ...], group: str
) -> None:
    figures = _build(_inputs(**{input_name.replace(".", "__"): unreadable}))

    assert all(figures[key] is None for key in figure_keys)
    assert input_name in figures["unread"][group]
    assert figures["seats_total"] == 6


def test_an_input_missing_from_the_status_is_unread_like_one_with_no_value() -> None:
    inputs = _inputs()
    del inputs["load"]

    figures = _build(inputs)

    assert figures["load"] is None
    assert "load" in figures["unread"]["load"]


def test_the_reading_is_as_old_as_the_oldest_input_shown() -> None:
    figures = _build(_inputs(load=_metric(1.0, age=2.0), memory__available=_metric(40.0, age=31.6)))

    assert figures["measured_at"] == round(NOW - 31.6)


class TestReadingThePublishedRow(TestCase):
    def _publish(self, *, measured_age: float = 5.0, worker: str = "worker-0") -> FactoryFiguresJson:
        now = timezone.now()
        figures = build_factory_figures(
            _status(_inputs(load=_metric(2.0, age=measured_age))),
            3,
            now=now.timestamp(),
            worker=worker,
        )
        FactoryFigures.objects.publish(worker, figures, now=now)
        return figures

    def test_a_reading_with_no_published_row_is_every_figure_null_with_a_reason(self) -> None:
        figures = read_factory_figures(timezone.now().timestamp())

        assert figures["seats_total"] is None
        assert figures["queued"] is None
        assert figures["measured_at"] is None
        assert "no worker has published" in figures["unread"]["seats"]

    def test_a_fresh_row_is_read_back_unchanged(self) -> None:
        published = self._publish()

        assert read_factory_figures(timezone.now().timestamp()) == published

    def test_a_row_older_than_the_admission_s_own_limit_nulls_every_figure_and_keeps_its_time(self) -> None:
        published = self._publish(measured_age=STALE_AFTER_SECONDS + 30)

        figures = read_factory_figures(timezone.now().timestamp())

        assert figures["seats_total"] is None
        assert figures["memory_total_gib"] is None
        assert figures["queued"] is None
        assert figures["measured_at"] == published["measured_at"]
        assert figures["worker"] == "worker-0"
        assert "older than" in figures["unread"]["seats"]

    def test_publishing_twice_leaves_one_row_and_the_newest_figures(self) -> None:
        self._publish(worker="worker-0")
        second = self._publish(worker="worker-0")

        assert FactoryFigures.objects.count() == 1
        assert FactoryFigures.objects.get().figures == second

    def test_a_row_published_a_moment_ago_is_recent_and_another_workers_is_not(self) -> None:
        self._publish(worker="worker-0")
        now = timezone.now()

        assert FactoryFigures.objects.published_within("worker-0", dt.timedelta(seconds=15), now=now)
        assert not FactoryFigures.objects.published_within("worker-1", dt.timedelta(seconds=15), now=now)
        later = now + dt.timedelta(seconds=16)
        assert not FactoryFigures.objects.published_within("worker-0", dt.timedelta(seconds=15), now=later)


class TestTheGroupedTaskStatusCount(TestCase):
    def test_every_status_is_counted_in_one_grouped_read_with_absent_ones_at_zero(self) -> None:
        TaskFactory.create_batch(2, status=Task.Status.PENDING)
        TaskFactory(status=Task.Status.COMPLETED)

        counts = Task.objects.status_counts()

        assert counts[Task.Status.PENDING] == 2
        assert counts[Task.Status.COMPLETED] == 1
        assert counts[Task.Status.FAILED] == 0
        assert set(counts) == {status.value for status in Task.Status}

    def test_a_restriction_counts_only_the_statuses_it_names(self) -> None:
        TaskFactory(status=Task.Status.PENDING)
        TaskFactory(status=Task.Status.COMPLETED)

        counts = Task.objects.status_counts((Task.Status.PENDING, Task.Status.CLAIMED))

        assert counts == {Task.Status.PENDING: 1, Task.Status.CLAIMED: 0}
