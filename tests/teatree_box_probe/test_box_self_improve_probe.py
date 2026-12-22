"""The deep box probe must notice when the unattended repair chain stops advancing."""

import datetime as dt
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.tasks import TaskResultStatus
from django.test import TestCase, override_settings
from django_tasks_db.models import DBTaskResult

from teatree.box_probe import box_probe
from teatree.box_probe.box_probe import State
from teatree.deployment_mode import OFF, SELF_IMPROVE_OBSERVE_SETTING
from teatree.loops.enable_verdict import FleetAdmission
from teatree.loops.timer_reconciler import run_self_improve
from teatree.task_queues import tasks_setting
from tests.test_deployment_mode import PERSONAL, deployed

_NOW = dt.datetime(2026, 9, 25, 12, 0, tzinfo=dt.UTC)
_CADENCE = 1800
_GRACE = 300
_RUNNING_LIMIT = 900


def _row(
    tmp_path: Path,
    *,
    times: tuple[dt.datetime | None, dt.datetime | None] | Exception = (None, None),
    last_outcome: str | None = None,
    admission: FleetAdmission = FleetAdmission.ADMITS,
    ages: tuple[int, int] = (600, 600),
):
    health_dir = tmp_path / "health"
    health_dir.mkdir()
    lock = health_dir / "worker.pid"
    lock.write_text("worker", encoding="ascii")
    os.utime(lock, (_NOW.timestamp() - ages[0], _NOW.timestamp() - ages[0]))
    boot = health_dir / "boot-latest"
    boot.write_text("status=ready\n", encoding="ascii")
    os.utime(boot, (_NOW.timestamp() - ages[1], _NOW.timestamp() - ages[1]))
    with (
        patch.dict(os.environ, {"T3_WORKER_HEALTH_DIR": str(health_dir)}),
        patch.object(box_probe, "read_fleet_admission", return_value=admission, create=True),
        patch.object(box_probe, "_self_improve_task_times", create=True) as task_times,
        patch.object(box_probe, "_self_improve_last_outcome", return_value=last_outcome, create=True),
        patch.object(box_probe, "timezone", create=True) as clock,
    ):
        clock.now.return_value = _NOW
        if isinstance(times, Exception):
            task_times.side_effect = times
        else:
            task_times.return_value = times
        return box_probe.self_improve_row()


def test_future_ready_successor_proves_unattended_progress(tmp_path: Path) -> None:
    row = _row(tmp_path, times=(_NOW + dt.timedelta(seconds=_CADENCE), None))
    assert row.check == "self_improve"
    assert row.state is State.OK


def test_ready_successor_does_not_hide_failed_last_cycle(tmp_path: Path) -> None:
    row = _row(tmp_path, times=(_NOW + dt.timedelta(seconds=_CADENCE), None), last_outcome="error")
    assert row.state is State.RED
    assert "last scan failed" in row.detail


def test_intentionally_skipped_cycle_warns_without_claiming_failure(tmp_path: Path) -> None:
    row = _row(tmp_path, times=(_NOW + dt.timedelta(seconds=_CADENCE), None), last_outcome="skipped")
    assert row.state is State.WARN
    assert "skipped" in row.detail


def test_skipped_cycle_does_not_hide_overdue_successor(tmp_path: Path) -> None:
    row = _row(tmp_path, times=(_NOW - dt.timedelta(seconds=_GRACE + 1), None), last_outcome="skipped")
    assert row.state is State.RED
    assert "overdue" in row.detail


def test_degraded_scan_does_not_hide_overdue_successor(tmp_path: Path) -> None:
    row = _row(tmp_path, times=(_NOW - dt.timedelta(seconds=_GRACE + 1), None), last_outcome="degraded")
    assert row.state is State.RED
    assert "overdue" in row.detail


def test_missing_successor_is_red_after_startup_grace(tmp_path: Path) -> None:
    assert _row(tmp_path).state is State.RED


@pytest.mark.parametrize(
    ("env", "state"),
    [
        pytest.param({SELF_IMPROVE_OBSERVE_SETTING: OFF}, State.OK, id="company-off"),
        pytest.param({**PERSONAL, SELF_IMPROVE_OBSERVE_SETTING: OFF}, State.OK, id="personal-off"),
        pytest.param(PERSONAL, State.RED, id="personal-observes"),
        pytest.param({**PERSONAL, SELF_IMPROVE_OBSERVE_SETTING: " "}, State.RED, id="personal-blank"),
    ],
)
def test_a_deployment_that_switches_the_chain_off_has_no_successor_to_miss(
    tmp_path: Path, env: dict[str, str], state: State
) -> None:
    with deployed(env):
        row = _row(tmp_path)

    assert (row.state, "switched off" in row.detail) == (state, state is State.OK)


def test_overdue_successor_is_red_after_due_time_plus_grace(tmp_path: Path) -> None:
    overdue = _NOW - dt.timedelta(seconds=_GRACE + 1)
    assert _row(tmp_path, times=(overdue, None)).state is State.RED


def test_overdue_successor_during_fresh_init_gets_startup_grace(tmp_path: Path) -> None:
    overdue = _NOW - dt.timedelta(seconds=_GRACE + 1)
    assert _row(tmp_path, times=(overdue, None), ages=(30, 30)).state is State.WARN


def test_repeated_worker_restarts_cannot_hide_overdue_successor(tmp_path: Path) -> None:
    overdue = _NOW - dt.timedelta(seconds=_GRACE + 1)
    assert _row(tmp_path, times=(overdue, None), ages=(30, 600)).state is State.RED


def test_ready_successor_at_due_time_plus_grace_is_not_yet_red(tmp_path: Path) -> None:
    due = _NOW - dt.timedelta(seconds=_GRACE)
    assert _row(tmp_path, times=(due, None)).state is State.OK


def test_recent_running_pre_rearm_is_warn_not_red(tmp_path: Path) -> None:
    assert _row(tmp_path, times=(None, _NOW - dt.timedelta(seconds=30))).state is State.WARN


def test_stuck_running_without_successor_is_red(tmp_path: Path) -> None:
    assert _row(tmp_path, times=(None, _NOW - dt.timedelta(seconds=_GRACE + 1))).state is State.RED


def test_stuck_running_is_red_even_with_fresh_ready_successor(tmp_path: Path) -> None:
    assert (
        _row(
            tmp_path,
            times=(_NOW + dt.timedelta(seconds=_CADENCE), _NOW - dt.timedelta(seconds=_RUNNING_LIMIT + 1)),
        ).state
        is State.RED
    )


def test_stale_running_row_during_fresh_init_gets_startup_grace(tmp_path: Path) -> None:
    row = _row(
        tmp_path,
        times=(_NOW + dt.timedelta(seconds=_CADENCE), _NOW - dt.timedelta(seconds=_RUNNING_LIMIT + 1)),
        ages=(30, 30),
    )
    assert row.state is State.WARN


def test_old_running_without_successor_during_fresh_init_gets_startup_grace(tmp_path: Path) -> None:
    row = _row(tmp_path, times=(None, _NOW - dt.timedelta(seconds=_RUNNING_LIMIT + 1)), ages=(30, 30))
    assert row.state is State.WARN


def test_repeated_worker_restarts_cannot_hide_stuck_running_task(tmp_path: Path) -> None:
    row = _row(tmp_path, times=(None, _NOW - dt.timedelta(seconds=_RUNNING_LIMIT + 1)), ages=(30, 600))
    assert row.state is State.RED


def test_slow_running_scan_at_deadline_is_not_falsely_red(tmp_path: Path) -> None:
    assert (
        _row(tmp_path, times=(_NOW + dt.timedelta(seconds=_CADENCE), _NOW - dt.timedelta(seconds=_RUNNING_LIMIT))).state
        is State.OK
    )


def test_missing_successor_during_worker_startup_is_warn(tmp_path: Path) -> None:
    assert _row(tmp_path, ages=(30, 30)).state is State.WARN


def test_repeated_worker_restarts_cannot_hide_missing_successor(tmp_path: Path) -> None:
    assert _row(tmp_path, ages=(30, 600)).state is State.RED


def test_all_off_posture_is_not_an_unattended_progress_incident(tmp_path: Path) -> None:
    assert _row(tmp_path, admission=FleetAdmission.NONE).state is State.WARN


def test_unreadable_task_state_is_red_even_if_fleet_is_all_off(tmp_path: Path) -> None:
    row = _row(tmp_path, admission=FleetAdmission.NONE, times=DatabaseError("secret DB path"))
    assert row.state is State.RED
    assert "secret DB path" not in row.detail


def test_unreadable_admission_is_red(tmp_path: Path) -> None:
    assert _row(tmp_path, admission=FleetAdmission.UNREADABLE).state is State.RED


@override_settings(TASKS=tasks_setting())
class TestSelfImproveTaskRead(TestCase):
    def test_probe_reads_the_real_durable_self_improve_task_path(self) -> None:
        DBTaskResult.objects.filter(task_path=run_self_improve.module_path).delete()
        due = _NOW + dt.timedelta(seconds=_CADENCE)
        run_self_improve.using(run_after=due).enqueue()
        assert box_probe._self_improve_task_times() == (due, None)

        DBTaskResult.objects.filter(task_path=run_self_improve.module_path).update(
            status=TaskResultStatus.RUNNING, started_at=_NOW
        )
        assert box_probe._self_improve_task_times() == (None, _NOW)

    def test_probe_reads_last_body_result_after_this_boot(self) -> None:
        DBTaskResult.objects.filter(task_path=run_self_improve.module_path).delete()
        run_self_improve.using(run_after=_NOW).enqueue()
        task = DBTaskResult.objects.get(task_path=run_self_improve.module_path)

        with tempfile.TemporaryDirectory() as directory:
            health_dir = Path(directory)
            boot = health_dir / "boot-latest"
            boot.write_text("status=ready\n", encoding="ascii")
            os.utime(boot, (_NOW.timestamp() - 60, _NOW.timestamp() - 60))
            DBTaskResult.objects.filter(pk=task.pk).update(
                status=TaskResultStatus.SUCCESSFUL,
                started_at=_NOW - dt.timedelta(seconds=30),
                finished_at=_NOW,
                return_value={"error": 1},
            )
            assert box_probe._self_improve_last_outcome(health_dir) == "error"

            DBTaskResult.objects.filter(pk=task.pk).update(return_value={"ran": 1})
            assert box_probe._self_improve_last_outcome(health_dir) is None

            DBTaskResult.objects.filter(pk=task.pk).update(return_value={"skipped": 1})
            assert box_probe._self_improve_last_outcome(health_dir) == "skipped"

            DBTaskResult.objects.filter(pk=task.pk).update(return_value={"off": 1})
            assert box_probe._self_improve_last_outcome(health_dir) is None

            DBTaskResult.objects.filter(pk=task.pk).update(return_value={"ran": 1, "degraded": "unknown"})
            assert box_probe._self_improve_last_outcome(health_dir) == "invalid"

            os.utime(boot, (_NOW.timestamp() + 60, _NOW.timestamp() + 60))
            DBTaskResult.objects.filter(pk=task.pk).update(return_value={"error": 1})
            assert box_probe._self_improve_last_outcome(health_dir) is None

    def test_old_deploy_task_finishing_after_boot_is_not_new_scan_failure(self) -> None:
        DBTaskResult.objects.filter(task_path=run_self_improve.module_path).delete()
        run_self_improve.using(run_after=_NOW).enqueue()
        task = DBTaskResult.objects.get(task_path=run_self_improve.module_path)
        with tempfile.TemporaryDirectory() as directory:
            health_dir = Path(directory)
            boot = health_dir / "boot-latest"
            boot.write_text("status=ready\n", encoding="ascii")
            os.utime(boot, (_NOW.timestamp() - 60, _NOW.timestamp() - 60))
            DBTaskResult.objects.filter(pk=task.pk).update(
                status=TaskResultStatus.FAILED,
                started_at=_NOW - dt.timedelta(seconds=90),
                finished_at=_NOW,
                return_value={"error": 1},
            )
            assert box_probe._self_improve_last_outcome(health_dir) is None
