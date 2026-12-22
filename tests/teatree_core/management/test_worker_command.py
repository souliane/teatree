"""manage.py worker — the singleton loop-timer worker command.

The command wires the flock singleton + SIGTERM/SIGINT handlers around the
:class:`teatree.loops.worker.LoopWorker`; a second invocation while one holds the
flock refuses with a non-zero exit. Collaborators are stubbed so the test never
spawns a real, forever-blocking worker or mutates the process's signal handlers.

Losing the race is also RECORDED: the supervisor restarts the refused worker
forever, so the count of consecutive identical refusals is the only thing that can tell
a deploy hand-over apart from a race this deployment can never win.
"""

import os
import select
import signal
import subprocess
import sys
from contextlib import nullcontext
from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import call, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, OperationalError, ProgrammingError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree import paths
from teatree.config.control_database import URL_SETTING
from teatree.core.management.commands import worker as worker_command
from teatree.core.management.commands.worker import STARVED_EXIT
from teatree.core.models import Session, Task, TaskAttempt, Ticket, WorkerGeneration
from teatree.core.repair_loop import max_phase_iterations
from teatree.core.worktree.recovery_sweeps import run_boot_sweeps
from teatree.loop.slack_answer.coordinator_keeper import keep_the_coordinator
from teatree.utils import singleton as singleton_mod
from teatree.utils.singleton import WORKER_SINGLETON, AlreadyRunningError, ExecutionContext, flock_is_held
from teatree.utils.singleton_refusals import ESCALATION_THRESHOLD, read_streak, record_refusal
from tests._test_home import home_under
from tests.teatree_core._generation_registry import generation_database_error, missing_generation_registry

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

_OUTSIDE_HOLDER = ExecutionContext(pid_namespace="pid:[1]", hostname="box", role="")


_STARTUP_BUDGET_S = 120
_LOCK_ATTEMPT_BUDGET_S = 10
_SECOND_WORKER = (
    "from teatree.utils.singleton import AlreadyRunningError, WORKER_SINGLETON, "
    "singleton, worker_control_lock_path\n"
    "print('READY', flush=True)\n"
    "try:\n"
    "    with singleton(WORKER_SINGLETON, pid_path=worker_control_lock_path(primary=True)):\n"
    "        raise SystemExit(1)\n"
    "except AlreadyRunningError:\n"
    "    raise SystemExit(0)\n"
)


def _run_second_worker(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a competing worker; only the lock attempt after its READY line is timed, not interpreter start-up."""
    child = subprocess.Popen(
        [sys.executable, "-c", _SECOND_WORKER],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert child.stdout is not None
    try:
        ready, _, _ = select.select([child.stdout], [], [], _STARTUP_BUDGET_S)
        assert ready, f"second worker never printed READY within {_STARTUP_BUDGET_S}s"
        assert child.stdout.readline().strip() == "READY"
        stdout, stderr = child.communicate(timeout=_LOCK_ATTEMPT_BUDGET_S)
    finally:
        child.kill()
        child.wait()
    return subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)


@pytest.fixture(autouse=True)
def _singleton_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point both worker locks and the refusal ledger at a per-test dir.

    The tests that let the command really acquire the singleton would otherwise all
    race on one shared lock file, so two xdist workers refuse each other.
    """
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.delenv("FACTORY_GENERATION", raising=False)
    monkeypatch.setattr("teatree.utils.singleton.DATA_DIR", data)
    monkeypatch.setattr("teatree.utils.singleton_refusals.DATA_DIR", data)
    return data


def _refuse_from_outside(_name: str) -> None:
    raise AlreadyRunningError(WORKER_SINGLETON, 4321, Path("worker.pid"), holder_context=_OUTSIDE_HOLDER)


def test_runs_the_worker_under_the_singleton_and_installs_signals() -> None:
    with (
        patch("teatree.loops.worker.LoopWorker") as worker_cls,
        patch("teatree.core.management.commands.worker.signal.signal") as signal_signal,
    ):
        call_command("worker")
    worker_cls.return_value.run.assert_called_once_with()
    assert signal_signal.call_count == 4  # Stop, yield and hand-back signals.


def test_worker_holds_the_isolated_control_state_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "data" / "control-db.worker.pid"

    def check_running() -> None:
        assert flock_is_held(WORKER_SINGLETON, pid_path=lock_path)

    with (
        patch("teatree.loops.worker.LoopWorker") as worker_cls,
        patch("teatree.core.management.commands.worker.signal.signal"),
    ):
        worker_cls.return_value.run.side_effect = check_running
        call_command("worker")
    assert not flock_is_held(WORKER_SINGLETON, pid_path=lock_path)


def test_worker_holds_the_control_state_lock_while_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    control = tmp_path / "control"
    monkeypatch.setattr(paths, "_TRUE_CANONICAL_DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("T3_CONTROL_DB_DIR", str(control))
    db_lock = control / "control-db.worker.pid"

    def second_worker_exit() -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(tmp_path / "other-home")
        env["T3_DATA_DIR"] = str(tmp_path / "other-worker-state")
        env["T3_CONTROL_DB_DIR"] = str(control)
        env.pop("XDG_DATA_HOME", None)
        return _run_second_worker(env)

    def check_running() -> None:
        assert flock_is_held(WORKER_SINGLETON, pid_path=db_lock)
        result = second_worker_exit()
        assert result.returncode == 0, result.stderr

    with (
        patch("teatree.loops.worker.LoopWorker") as worker_cls,
        patch("teatree.core.management.commands.worker.signal.signal"),
    ):
        worker_cls.return_value.run.side_effect = check_running
        call_command("worker")
    assert not flock_is_held(WORKER_SINGLETON, pid_path=db_lock)
    assert second_worker_exit().returncode == 1


def test_direct_worker_command_refuses_a_control_database_under_pytest_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = home_under(tmp_path / "pytest-of-worker")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(URL_SETTING, "postgresql://teatree:secret@db.example:5432/control")
    with (
        patch.object(singleton_mod, "singleton", return_value=nullcontext()),
        patch.object(worker_command, "current_generation", return_value=None),
        patch("teatree.utils.singleton_refusals.clear_refusals"),
        patch("teatree.loops.worker.LoopWorker"),
        patch.object(worker_command.signal, "signal"),
        pytest.raises(RuntimeError, match="would connect to the control database"),
    ):
        call_command("worker")


def test_deployed_worker_holds_a_separate_health_lock_only_while_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    health_dir = tmp_path / "health"
    health_dir.mkdir()
    monkeypatch.setenv("T3_WORKER_HEALTH_DIR", str(health_dir))
    health_lock = health_dir / "worker.pid"

    def check_running() -> None:
        assert flock_is_held("worker-health", pid_path=health_lock)

    with (
        patch("teatree.loops.worker.LoopWorker") as worker_cls,
        patch("teatree.core.management.commands.worker.signal.signal"),
    ):
        worker_cls.return_value.run.side_effect = check_running
        call_command("worker")
    assert not flock_is_held("worker-health", pid_path=health_lock)


def test_second_instance_refuses_with_nonzero_exit() -> None:
    def _raise(_name: str) -> None:
        name = "worker"
        raise AlreadyRunningError(name, 4321, Path(name).with_suffix(".pid"))

    with (
        patch("teatree.utils.singleton.singleton", side_effect=_raise),
        pytest.raises(SystemExit) as exc,
    ):
        call_command("worker")
    assert exc.value.code == 1


def test_a_successful_acquire_forgets_the_standing_streak() -> None:
    record_refusal(WORKER_SINGLETON, fingerprint="foreign")
    with (
        patch("teatree.loops.worker.LoopWorker"),
        patch("teatree.core.management.commands.worker.signal.signal"),
    ):
        call_command("worker")
    assert read_streak(WORKER_SINGLETON) is None


def test_a_refusal_names_where_the_holder_is(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch(
            "teatree.utils.singleton.current_context",
            return_value=ExecutionContext(pid_namespace="pid:[2]", hostname="this-box", role="worker"),
        ),
        patch("teatree.utils.singleton.singleton", side_effect=_refuse_from_outside),
        pytest.raises(SystemExit),
    ):
        call_command("worker")
    assert "NOT resolvable here" in capsys.readouterr().err


def test_the_first_refusals_stay_an_ordinary_nonzero_exit() -> None:
    for _ in range(ESCALATION_THRESHOLD - 1):
        with (
            patch("teatree.utils.singleton.singleton", side_effect=_refuse_from_outside),
            pytest.raises(SystemExit) as exc,
        ):
            call_command("worker")
        assert exc.value.code == 1


def test_repeated_identical_refusals_escalate(capsys: pytest.CaptureFixture[str]) -> None:
    codes: list[int | str | None] = []
    for _ in range(ESCALATION_THRESHOLD):
        with (
            patch("teatree.utils.singleton.singleton", side_effect=_refuse_from_outside),
            pytest.raises(SystemExit) as exc,
        ):
            call_command("worker")
        codes.append(exc.value.code)
    assert codes[-1] == STARVED_EXIT
    escalation = capsys.readouterr().err
    assert f"{ESCALATION_THRESHOLD} times running" in escalation
    assert "t3 doctor check" in escalation


def test_a_changed_reason_restarts_the_count() -> None:
    def _refuse_from_a_sibling(_name: str) -> None:
        sibling = ExecutionContext(pid_namespace="pid:[3]", hostname="box", role="admin")
        raise AlreadyRunningError(WORKER_SINGLETON, 99, Path("worker.pid"), holder_context=sibling)

    for _ in range(ESCALATION_THRESHOLD - 1):
        with (
            patch("teatree.utils.singleton.singleton", side_effect=_refuse_from_outside),
            pytest.raises(SystemExit),
        ):
            call_command("worker")
    with (
        patch("teatree.utils.singleton.singleton", side_effect=_refuse_from_a_sibling),
        pytest.raises(SystemExit) as exc,
    ):
        call_command("worker")
    assert exc.value.code == 1
    streak = read_streak(WORKER_SINGLETON)
    assert streak is not None
    assert streak.count == 1


class TestTheWorkerActivatesItsGeneration(TestCase):
    _SHA = "8" * 40

    def _boot(self, generation: str) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": generation}),
            patch("teatree.loops.worker.LoopWorker"),
            patch("teatree.core.management.commands.worker.signal.signal"),
        ):
            call_command("worker")

    def test_an_image_worker_activates_its_generation(self) -> None:
        self._boot(self._SHA)

        assert WorkerGeneration.objects.state_of(self._SHA) == WorkerGeneration.State.ACTIVE

    def test_a_legacy_worker_registers_nothing(self) -> None:
        self._boot("")

        assert not WorkerGeneration.objects.exists()

    def test_a_refused_worker_activates_nothing(self) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": self._SHA}),
            patch("teatree.utils.singleton.singleton", side_effect=_refuse_from_outside),
            pytest.raises(SystemExit),
        ):
            call_command("worker")

        assert not WorkerGeneration.objects.exists()


class TestTheWorkerStandsByAsASuccessor(TestCase):
    _PREDECESSOR = "7" * 40
    _SUCCESSOR = "8" * 40

    def test_a_worker_started_with_a_standby_window_takes_the_registry_over_in_one_step(self) -> None:
        WorkerGeneration.objects.boot(self._PREDECESSOR).begin_drain(deadline=timezone.now() + timedelta(hours=1))
        WorkerGeneration.objects.register(self._SUCCESSOR)

        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": self._SUCCESSOR, worker_command.STANDBY_ENV: "1"}),
            patch("teatree.loops.worker.LoopWorker"),
            patch("teatree.core.management.commands.worker.signal.signal"),
        ):
            call_command("worker")

        states = (
            WorkerGeneration.objects.state_of(self._SUCCESSOR),
            WorkerGeneration.objects.state_of(self._PREDECESSOR),
        )
        assert states == (WorkerGeneration.State.ACTIVE, WorkerGeneration.State.RETIRED)


@pytest.mark.parametrize(
    ("delivered", "calls"),
    [
        pytest.param((signal.SIGTERM,), [call.run(), call.request_checkpoint_stop()], id="a container stop"),
        pytest.param(
            (signal.SIGTERM, signal.SIGTERM),
            [call.run(), call.request_checkpoint_stop(), call.request_stop()],
            id="a second stop",
        ),
        pytest.param(
            (signal.SIGTERM, signal.SIGINT),
            [call.run(), call.request_checkpoint_stop(), call.request_stop()],
            id="an interrupt during the checkpoint",
        ),
        pytest.param((signal.SIGINT,), [call.run(), call.request_stop()], id="an interrupt"),
        pytest.param(
            (signal.SIGUSR1, signal.SIGTERM),
            [call.run(), call.request_checkpoint_stop(), call.request_checkpoint_stop()],
            id="a hand-over yield",
        ),
    ],
)
def test_a_first_sigterm_parks_the_runs_and_any_other_stop_signal_stops_at_once(
    delivered: tuple[int, ...], calls: list[object]
) -> None:
    handlers: dict[int, Callable[[int, FrameType | None], None]] = {}

    def deliver_signals() -> None:
        for signum in delivered:
            handlers[signum](signum, None)

    with (
        patch("teatree.loops.worker.LoopWorker") as worker_cls,
        patch("teatree.core.management.commands.worker.signal.signal", side_effect=handlers.__setitem__),
    ):
        worker_cls.return_value.run.side_effect = deliver_signals
        call_command("worker")

    assert worker_cls.return_value.method_calls == calls


class TestAPlainBootRetiresTheGenerationItReplaces(TestCase):
    _PREDECESSOR = "5" * 40
    _SUCCESSOR = "6" * 40

    def test_the_old_generation_is_failed_and_its_driven_claim_is_requeued_by_the_next_sweep(self) -> None:
        WorkerGeneration.objects.boot(self._PREDECESSOR)
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        with patch.dict("os.environ", {"FACTORY_GENERATION": self._PREDECESSOR}):
            task.claim(claimed_by="worker-old", lease_seconds=900)
        Task.objects.filter(pk=task.pk).update(
            owner_pid=4242, owner_pid_namespace="pid:[the-old-pod]", owner_driving_since=timezone.now()
        )

        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": self._SUCCESSOR}),
            patch("teatree.loops.worker.LoopWorker"),
            patch("teatree.core.management.commands.worker.signal.signal"),
        ):
            call_command("worker")
            run_boot_sweeps()

        task.refresh_from_db()
        assert WorkerGeneration.objects.state_of(self._PREDECESSOR) == WorkerGeneration.State.FAILED
        assert WorkerGeneration.objects.state_of(self._SUCCESSOR) == WorkerGeneration.State.ACTIVE
        assert task.status == Task.Status.PENDING

    def test_the_resident_coordinator_over_the_iteration_cap_is_handed_back_and_no_second_one_starts(self) -> None:
        WorkerGeneration.objects.boot(self._PREDECESSOR)
        resident = keep_the_coordinator("")
        assert resident is not None
        for _ in range(max_phase_iterations(resident.ticket, resident.phase)):
            TaskAttempt.objects.create(task=resident, ended_at=timezone.now(), exit_code=0)
        with patch.dict("os.environ", {"FACTORY_GENERATION": self._PREDECESSOR}):
            resident.claim(claimed_by="worker-old", lease_seconds=900)
        Task.objects.filter(pk=resident.pk).update(
            owner_pid=4242, owner_pid_namespace="pid:[the-old-pod]", owner_driving_since=timezone.now()
        )

        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": self._SUCCESSOR}),
            patch("teatree.loops.worker.LoopWorker"),
            patch("teatree.core.management.commands.worker.signal.signal"),
        ):
            call_command("worker")
            run_boot_sweeps()

        resident.refresh_from_db()
        assert (resident.status, resident.reclaim_count) == (Task.Status.PENDING, 1)
        assert not resident.attempts.filter(error__startswith="lease_expired").exists()
        assert keep_the_coordinator("") is None


class TestTheWorkerRefusesTerminalGenerations(TestCase):
    _SHA = "9" * 40

    def _assert_refused(self, row: WorkerGeneration) -> None:
        before = row.state
        stderr = StringIO()
        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": self._SHA}),
            patch("teatree.loops.worker.LoopWorker") as worker_cls,
            patch("teatree.core.management.commands.worker.signal.signal"),
            pytest.raises((SystemExit, CommandError)) as refused,
        ):
            call_command("worker", stderr=stderr)

        error = refused.value
        code = error.code if isinstance(error, SystemExit) else error.returncode
        assert code != 0
        message = stderr.getvalue() + str(error)
        assert self._SHA[:12] in message
        assert before in message
        worker_cls.assert_not_called()
        row.refresh_from_db()
        assert row.state == before

    def test_a_failed_generation_exits_without_starting_or_retrying(self) -> None:
        row = WorkerGeneration.objects.register(self._SHA)
        row.fail(reason="verification failed")

        self._assert_refused(row)

    def test_a_retired_generation_exits_without_starting_or_retrying(self) -> None:
        row = WorkerGeneration.objects.boot(self._SHA)
        row.begin_drain(deadline=timezone.now())
        row.retire()

        self._assert_refused(row)

    def test_a_draining_generation_keeps_running(self) -> None:
        row = WorkerGeneration.objects.boot(self._SHA)
        row.begin_drain(deadline=timezone.now())
        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": self._SHA}),
            patch("teatree.loops.worker.LoopWorker") as worker_cls,
            patch("teatree.core.management.commands.worker.signal.signal"),
        ):
            call_command("worker")

        worker_cls.return_value.run.assert_called_once_with()
        row.refresh_from_db()
        assert row.state == WorkerGeneration.State.DRAINING


class TestWorkerBootWithoutTheGenerationRegistry(TestCase):
    _SHA = "7" * 40

    def test_a_missing_registry_is_unregistered_and_the_worker_runs(self) -> None:
        stderr = StringIO()
        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": self._SHA}),
            patch("teatree.loops.worker.LoopWorker") as worker_cls,
            patch("teatree.core.management.commands.worker.signal.signal"),
            missing_generation_registry(),
        ):
            call_command("worker", stderr=stderr)

        worker_cls.return_value.run.assert_called_once_with()
        assert "unregistered" in stderr.getvalue().lower()
        assert self._SHA[:12] in stderr.getvalue()
        assert not WorkerGeneration.objects.exists()

    def test_an_unmarked_legacy_worker_needs_no_registry(self) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": ""}),
            patch("teatree.loops.worker.LoopWorker") as worker_cls,
            patch("teatree.core.management.commands.worker.signal.signal"),
            missing_generation_registry(),
            CaptureQueriesContext(connection) as queries,
        ):
            call_command("worker")

        worker_cls.return_value.run.assert_called_once_with()
        assert all(WorkerGeneration._meta.db_table not in query["sql"] for query in queries.captured_queries)
        assert not WorkerGeneration.objects.exists()

    def _assert_error_surfaces(self, error: DatabaseError) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_GENERATION": self._SHA}),
            patch("teatree.loops.worker.LoopWorker") as worker_cls,
            patch("teatree.core.management.commands.worker.signal.signal"),
            generation_database_error(error),
            pytest.raises(DatabaseError) as raised,
        ):
            call_command("worker")

        assert raised.value is error
        worker_cls.assert_not_called()
        assert not WorkerGeneration.objects.exists()

    def test_a_locked_database_is_not_unregistered(self) -> None:
        self._assert_error_surfaces(OperationalError("canceling statement due to lock timeout"))

    def test_a_broken_database_is_not_unregistered(self) -> None:
        self._assert_error_surfaces(DatabaseError("disk I/O error"))

    def test_an_unrelated_missing_table_is_not_unregistered(self) -> None:
        self._assert_error_surfaces(ProgrammingError('relation "unrelated_table" does not exist'))

    def test_a_missing_column_is_not_unregistered(self) -> None:
        self._assert_error_surfaces(
            ProgrammingError('column "missing" of relation "teatree_worker_generation" does not exist')
        )

    def test_a_permission_error_is_not_unregistered(self) -> None:
        self._assert_error_surfaces(ProgrammingError('permission denied for relation "teatree_worker_generation"'))
