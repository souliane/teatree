"""A successor worker stands by for the three singleton flocks, then takes them and the registry in one step.

Real flocks and a real registry: the deploy hands the worker lock from generation N to N+1 without a window in which a
third start can take it, and N+1 claims nothing until it holds all three.
"""

import fcntl
import os
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import WorkerGeneration
from teatree.utils import singleton as singleton_mod
from teatree.utils.singleton import (
    WORKER_SINGLETON,
    WORKER_SUCCESSOR_SINGLETON,
    AlreadyRunningError,
    flock_is_held,
    read_holder,
    singleton,
    worker_control_lock_path,
    worker_locks,
    worker_successor_lock_path,
)

SHA_N = "1" * 40
SHA_N_PLUS_1 = "2" * 40
HEALTH_LOCK = "worker-health"


@pytest.fixture(autouse=True)
def _lock_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(singleton_mod, "DATA_DIR", data)
    monkeypatch.setenv("T3_WORKER_HEALTH_DIR", str(tmp_path / "health"))
    return data


@pytest.fixture
def health_lock(tmp_path: Path) -> Path:
    return tmp_path / "health" / "worker.pid"


@pytest.fixture
def current_worker() -> Iterator[None]:
    with worker_locks():
        yield


class Successor:
    """A worker standing by on its own thread; ``finish`` proves it took over once the predecessor was gone."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self._leave = threading.Event()
        self._refusal: AlreadyRunningError | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            with worker_locks(standby_seconds=10):
                self.entered.set()
                self._leave.wait(timeout=10)
        except AlreadyRunningError as exc:
            self._refusal = exc

    def begin(self) -> None:
        self._thread.start()

    def await_slot(self) -> None:
        deadline = time.monotonic() + 5
        while read_holder(worker_successor_lock_path()) is None:
            assert self._refusal is None, f"the successor was refused its stand-by slot: {self._refusal}"
            assert time.monotonic() < deadline, "the successor never took its stand-by slot"
            time.sleep(0.02)

    def stand_by(self) -> None:
        self.begin()
        self.await_slot()

    def finish(self) -> None:
        assert self.entered.wait(timeout=5), "the successor never took over after the predecessor left"
        self._leave.set()
        self._thread.join(timeout=10)
        assert self._refusal is None


class TestSuccessorStandby:
    def test_the_successor_claims_nothing_until_it_holds_all_three_locks(self, health_lock: Path) -> None:
        successor = Successor()
        with singleton(WORKER_SINGLETON, pid_path=worker_control_lock_path()):
            successor.stand_by()
            assert not successor.entered.wait(timeout=0.5)
        assert successor.entered.wait(timeout=5)
        assert flock_is_held(WORKER_SINGLETON)
        assert flock_is_held(WORKER_SINGLETON, pid_path=worker_control_lock_path())
        assert flock_is_held(HEALTH_LOCK, pid_path=health_lock)
        successor.finish()

    def test_a_plain_start_is_refused_while_a_successor_stands_by(self) -> None:
        successor = Successor()
        with worker_locks():
            successor.stand_by()
            with pytest.raises(AlreadyRunningError, match=WORKER_SUCCESSOR_SINGLETON), worker_locks():
                pass
        successor.finish()

    def test_a_second_successor_is_refused_while_one_stands_by(self) -> None:
        successor = Successor()
        with worker_locks():
            successor.stand_by()
            with pytest.raises(AlreadyRunningError, match=WORKER_SUCCESSOR_SINGLETON), worker_locks(standby_seconds=1):
                pass
        successor.finish()

    def test_a_successor_waits_out_a_momentary_probe_of_its_stand_by_slot(self) -> None:
        successor = Successor()
        probe = os.open(worker_successor_lock_path(), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            with worker_locks():
                fcntl.flock(probe, fcntl.LOCK_EX)
                successor.begin()
                time.sleep(0.1)
                fcntl.flock(probe, fcntl.LOCK_UN)
                successor.await_slot()
        finally:
            os.close(probe)
        successor.finish()

    @pytest.mark.usefixtures("current_worker")
    def test_the_successor_gives_up_naming_the_holder_at_its_deadline(self) -> None:
        with pytest.raises(AlreadyRunningError, match=WORKER_SINGLETON), worker_locks(standby_seconds=0.3):
            pass
        assert not flock_is_held(WORKER_SUCCESSOR_SINGLETON, pid_path=worker_successor_lock_path())

    def test_a_plain_start_with_no_successor_holds_the_locks_only_while_it_runs(self, health_lock: Path) -> None:
        with worker_locks():
            assert flock_is_held(WORKER_SINGLETON)
            assert flock_is_held(HEALTH_LOCK, pid_path=health_lock)
        assert not flock_is_held(WORKER_SINGLETON)
        assert not flock_is_held(HEALTH_LOCK, pid_path=health_lock)

    def test_the_stand_by_slot_is_free_once_the_successor_holds_the_locks(self) -> None:
        with worker_locks(standby_seconds=1):
            assert not flock_is_held(WORKER_SUCCESSOR_SINGLETON, pid_path=worker_successor_lock_path())


class TestHandOver(TestCase):
    def _drained_predecessor(self) -> WorkerGeneration:
        predecessor = WorkerGeneration.objects.boot(SHA_N)
        predecessor.begin_drain(deadline=timezone.now() + timedelta(hours=1))
        return predecessor

    def test_the_successor_is_active_and_the_drained_predecessor_retired_in_one_step(self) -> None:
        predecessor = self._drained_predecessor()
        WorkerGeneration.objects.register(SHA_N_PLUS_1)

        successor = WorkerGeneration.objects.hand_over(SHA_N_PLUS_1)

        predecessor.refresh_from_db()
        assert (successor.state, predecessor.state) == (WorkerGeneration.State.ACTIVE, WorkerGeneration.State.RETIRED)

    def test_a_predecessor_that_died_undrained_is_failed_and_the_successor_activates(self) -> None:
        WorkerGeneration.objects.boot(SHA_N)
        WorkerGeneration.objects.register(SHA_N_PLUS_1)

        successor = WorkerGeneration.objects.hand_over(SHA_N_PLUS_1)

        predecessor = WorkerGeneration.objects.get(sha=SHA_N)
        assert (successor.state, predecessor.state) == (WorkerGeneration.State.ACTIVE, WorkerGeneration.State.FAILED)
        assert "displaced" in predecessor.failure_reason

    def test_a_failed_activation_leaves_the_predecessor_draining(self) -> None:
        predecessor = self._drained_predecessor()
        WorkerGeneration.objects.register(SHA_N_PLUS_1)

        with (
            patch.object(WorkerGeneration, "activate", side_effect=RuntimeError("write failed")),
            pytest.raises(RuntimeError, match="write failed"),
        ):
            WorkerGeneration.objects.hand_over(SHA_N_PLUS_1)

        predecessor.refresh_from_db()
        assert predecessor.state == WorkerGeneration.State.DRAINING

    def _assert_predecessor_still_draining(self, predecessor: WorkerGeneration, ended: WorkerGeneration) -> None:
        returned = WorkerGeneration.objects.hand_over(SHA_N_PLUS_1)

        predecessor.refresh_from_db()
        assert (returned.state, predecessor.state) == (ended.state, WorkerGeneration.State.DRAINING)

    def test_a_failed_successor_leaves_the_draining_predecessor_untouched(self) -> None:
        predecessor = self._drained_predecessor()
        successor = WorkerGeneration.objects.register(SHA_N_PLUS_1)
        successor.fail(reason="verification failed")

        self._assert_predecessor_still_draining(predecessor, successor)

    def test_a_retired_successor_leaves_the_draining_predecessor_untouched(self) -> None:
        predecessor = self._drained_predecessor()
        successor = WorkerGeneration.objects.boot(SHA_N_PLUS_1)
        successor.begin_drain(deadline=timezone.now())
        successor.retire()

        self._assert_predecessor_still_draining(predecessor, successor)

    def test_a_first_generation_with_no_predecessor_just_activates(self) -> None:
        assert WorkerGeneration.objects.hand_over(SHA_N).state == WorkerGeneration.State.ACTIVE
