"""Direct pytest runs share a bounded worker pool."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import MappingProxyType

import pytest

from teatree.quality.pytest_resource_contract import (
    INHERITED_LEASE_ENV,
    TOTAL_TEST_WORKERS_PER_CORE,
    PoolUnavailableError,
    WorkerSlotPool,
    bounded_auto_workers,
    nested_pytest_env,
)
from teatree.utils.ram_probe import available_cpu_count
from tests.teatree_quality.real_pytest_pool_support import (
    REPO,
    Deadline,
    ProbeSettings,
    created_workers,
    exit_code,
    kill_group,
    launch_pytest,
    live_workers,
    pytest_command,
    standalone_pytest_env,
    wait_for,
    worker_pids,
)


def _waits(stderr: Path) -> bool:
    return "; waiting" in stderr.read_text(encoding="utf-8")


def test_auto_workers_are_one_without_an_explicit_request() -> None:
    assert bounded_auto_workers(explicit=None) == 1


def test_explicit_ci_worker_budget_is_preserved() -> None:
    assert bounded_auto_workers(explicit="6") == 6


def test_outer_session_lease_is_inherited_by_its_descendants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(INHERITED_LEASE_ENV, raising=False)
    pool = WorkerSlotPool(tmp_path, capacity=2)
    with pool.session_lease(5) as outer:
        assert outer.workers == 2
        assert os.environ[INHERITED_LEASE_ENV] == f"{pool.path}:{os.getpid()}"
        with pool.session_lease(5) as nested:
            assert nested.workers == 1
    assert INHERITED_LEASE_ENV not in os.environ


_OUTER_RUN = MappingProxyType(
    {
        "DJANGO_SETTINGS_MODULE": "teatree.settings",
        "FACTORY_PYTEST_WORKER_LEASE": "/pool:1",
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "4",
        "PYTEST_ADDOPTS": "-o addopts=",
        "CI_NODE_INDEX": "2",
        "CI_NODE_TOTAL": "20",
        "PYTEST_CURRENT_TEST": "tests/test_x.py::test_y (call)",
        "PYTEST_XDIST_WORKER": "gw3",
        "PYTEST_XDIST_WORKER_COUNT": "4",
        "PYTEST_XDIST_TESTRUNUID": "abc",
    }
)


class TestNestedPytestEnv:
    def test_a_settings_module_left_in_this_process_does_not_reach_the_child_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name, value in _OUTER_RUN.items():
            monkeypatch.setenv(name, value)

        assert set(_OUTER_RUN) & nested_pytest_env().keys() == set()

    def test_a_caller_keeps_the_pool_share_and_options_it_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name, value in _OUTER_RUN.items():
            monkeypatch.setenv(name, value)
        kept = ("FACTORY_PYTEST_WORKER_LEASE", "PYTEST_XDIST_AUTO_NUM_WORKERS", "PYTEST_ADDOPTS")

        env = nested_pytest_env(keep=kept)

        assert {name: env.get(name) for name in kept} == {name: _OUTER_RUN[name] for name in kept}
        assert "DJANGO_SETTINGS_MODULE" not in env

    def test_the_parents_coverage_stays_unless_the_caller_leaves_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COV_CORE_SOURCE", "src")
        monkeypatch.setenv("COVERAGE_PROCESS_START", "pyproject.toml")

        measured, unmeasured = nested_pytest_env(), nested_pytest_env(coverage=False)

        assert {"COV_CORE_SOURCE", "COVERAGE_PROCESS_START"} <= measured.keys()
        assert {"COV_CORE_SOURCE", "COVERAGE_PROCESS_START"} & unmeasured.keys() == set()

    def test_the_callers_values_are_added_and_everything_else_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PATH", "/usr/bin")

        env = nested_pytest_env(PYTHONPATH="/repo")

        assert (env["PYTHONPATH"], env["PATH"]) == ("/repo", "/usr/bin")


_BOX_CAPACITY = available_cpu_count() * TOTAL_TEST_WORKERS_PER_CORE
_OVERLAP_SECONDS = 300
_HELD_SLOT_SECONDS = 180
_REAL_CAPACITY = max(2, _BOX_CAPACITY)
_BOUNDED_NODE = f"{__file__}::test_auto_workers_are_one_without_an_explicit_request"


class TestWorkerSlotPool:
    def test_takes_free_slots_up_to_the_request_and_never_more(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pool = WorkerSlotPool(tmp_path, capacity=3)
        with pool.acquire(9) as lease:
            assert lease.workers == 3
        assert "granted 3 of 9" in capsys.readouterr().err
        with pool.acquire(2) as lease:
            assert lease.workers == 2
        assert capsys.readouterr().err == ""

    @pytest.mark.timeout(5)
    def test_waits_for_one_slot_then_names_the_pool_and_its_holders(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pool = WorkerSlotPool(tmp_path, capacity=1)
        first = pool.acquire(1)
        acquired = threading.Event()

        def contender() -> None:
            with pool.acquire(1, poll_interval=0.01):
                acquired.set()

        thread = threading.Thread(target=contender)
        thread.start()
        assert not acquired.wait(0.2)
        first.release()
        assert acquired.wait(1)
        thread.join(timeout=1)
        stderr = capsys.readouterr().err
        assert stderr.count(f"has no free slots (capacity 1); holder pid {os.getpid()}; waiting") == 1
        assert str(pool.path) in stderr

    @pytest.mark.timeout(5)
    def test_release_frees_every_held_slot(self, tmp_path: Path) -> None:
        pool = WorkerSlotPool(tmp_path, capacity=3)
        with pool.acquire(2) as first, pool.acquire(1) as second:
            assert first.workers + second.workers == 3
        with pool.acquire(3, poll_interval=0.01) as released:
            assert released.workers == 3

    @pytest.mark.parametrize("obstruction", ["parent-is-a-file", "slot-is-a-directory"])
    def test_an_unusable_pool_raises_naming_the_path(self, tmp_path: Path, obstruction: str) -> None:
        root = tmp_path / "root"
        path = root / "pytest-worker-slots"
        if obstruction == "parent-is-a-file":
            root.write_text("occupied")
        else:
            path.mkdir(parents=True)
            (path / "slot-0000.lock").mkdir()
        with pytest.raises(PoolUnavailableError, match="shared pytest worker pool") as error:
            WorkerSlotPool(root, capacity=1).acquire(1)
        assert str(path / "slot-0000.lock" if obstruction == "slot-is-a-directory" else path) in str(error.value)

    @pytest.mark.timeout(15)
    def test_a_smaller_participant_can_take_a_free_shared_slot(self, tmp_path: Path) -> None:
        script = (
            "import sys,time; from pathlib import Path; "
            "from teatree.quality.pytest_resource_contract import WorkerSlotPool; "
            "pool=WorkerSlotPool(Path(sys.argv[1]),capacity=int(sys.argv[2])); "
            "lease=pool.acquire(1); print(lease.workers,flush=True); time.sleep(float(sys.argv[3]))"
        )
        with subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path), "8", "10"],
            stdout=subprocess.PIPE,
            text=True,
        ) as holder:
            try:
                assert holder.stdout is not None
                assert holder.stdout.readline().strip() == "1"
                caller = subprocess.run(
                    [sys.executable, "-c", script, str(tmp_path), "1", "0"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                assert caller.returncode == 0, caller.stderr
                assert caller.stdout.strip() == "1"
            finally:
                holder.kill()


class TestRealPytestRunsDrawFromOneBoxPool:
    @pytest.mark.timeout(120)
    @pytest.mark.parametrize("capacity_state", ["corrupt", "unreadable"])
    def test_real_pytest_rebuilds_an_unusable_capacity_file(self, real_pytest_root: Path, capacity_state: str) -> None:
        slot_dir = real_pytest_root / "pytest-worker-slots"
        slot_dir.mkdir()
        capacity_file = slot_dir / "capacity.lock"
        capacity_file.write_text("corrupt" if capacity_state == "corrupt" else "3", encoding="utf-8")
        if capacity_state == "unreadable":
            capacity_file.chmod(0)
        result = subprocess.run(
            pytest_command("-o", "addopts=", "-n", "1", "-q", _BOUNDED_NODE),
            cwd=REPO,
            env={**standalone_pytest_env(real_pytest_root), "DJANGO_SETTINGS_MODULE": "teatree.settings"},
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert capacity_file.read_text(encoding="utf-8").strip() == str(_BOX_CAPACITY)

    @pytest.mark.timeout(_OVERLAP_SECONDS)
    def test_four_overlapping_runs_never_exceed_the_free_slots_and_each_waits_saying_why(
        self, real_pytest_root: Path
    ) -> None:
        deadline = Deadline.within(_OVERLAP_SECONDS)
        tmp_path = real_pytest_root
        pool = WorkerSlotPool(tmp_path, capacity=_REAL_CAPACITY)
        held = [pool.acquire(_REAL_CAPACITY - 2), pool.acquire(2)]
        runs = [
            launch_pytest(tmp_path, tmp_path, f"overlap-{index}", "-n", "4", settings=ProbeSettings(sleep=2))
            for index in range(4)
        ]
        try:
            wait_for(
                lambda: (
                    all(_waits(stderr) for _, _, stderr, _ in runs) or any(run.poll() is not None for run, *_ in runs)
                ),
                deadline=deadline,
            )
            assert all(_waits(stderr) for _, _, stderr, _ in runs), "\n".join(
                stderr.read_text(encoding="utf-8") for _, _, stderr, _ in runs if not _waits(stderr)
            )
            for _, _, stderr, _ in runs:
                assert str(pool.path) in stderr.read_text(encoding="utf-8")
                assert f"capacity {_REAL_CAPACITY}" in stderr.read_text(encoding="utf-8")
                assert f"holder pid {os.getpid()}" in stderr.read_text(encoding="utf-8")
            held.pop().release()
            peak = 0
            while any(run.poll() is None for run, _, _, _ in runs) and deadline.left():
                peak = max(peak, live_workers([pids for _, _, _, pids in runs]))
                time.sleep(0.05)
            assert all(exit_code(run, stderr, deadline) == 0 for run, _, stderr, _ in runs)
            assert 1 <= peak <= 2
            assert all(created_workers(stdout.read_text(encoding="utf-8")) >= 1 for _, stdout, _, _ in runs)
        finally:
            for run, _, _, _ in runs:
                kill_group(run)
            for lease in held:
                lease.release()

    @pytest.mark.timeout(150)
    @pytest.mark.parametrize(
        ("worker_request", "worker_args", "worker_cap"),
        [
            pytest.param("explicit-n", ("-n", "4"), None, id="explicit-n"),
            pytest.param("env-override-auto", ("-n", "auto"), "4", id="env-override-auto"),
        ],
    )
    def test_a_request_above_the_free_slots_is_clamped(
        self, real_pytest_root: Path, worker_request: str, worker_args: tuple[str, ...], worker_cap: str | None
    ) -> None:
        tmp_path = real_pytest_root
        capacity = max(4, _REAL_CAPACITY)
        with WorkerSlotPool(tmp_path, capacity=capacity).acquire(capacity - 2):
            run, stdout, stderr, pids = launch_pytest(
                tmp_path,
                tmp_path,
                worker_request,
                *worker_args,
                settings=ProbeSettings(worker_cap=worker_cap),
            )
            try:
                assert run.wait(timeout=120) == 0, stderr.read_text(encoding="utf-8")
                assert "; waiting" not in stderr.read_text(encoding="utf-8")
                created = created_workers(stdout.read_text(encoding="utf-8"))
                assert created == 2
                assert len(worker_pids(pids)) == created
                assert "granted 2 of 4" in stderr.read_text(encoding="utf-8")
            finally:
                kill_group(run)

    @pytest.mark.timeout(60)
    def test_an_unusable_pool_refuses_to_start_naming_the_path(self, real_pytest_root: Path) -> None:
        tmp_path = real_pytest_root
        root = tmp_path / "blocked"
        root.write_text("occupied")
        run, _, stderr, pids = launch_pytest(tmp_path, root, "unusable", "-n", "1")
        assert run.wait(timeout=45) == 4
        assert str(root / "pytest-worker-slots") in stderr.read_text(encoding="utf-8")
        assert not pids.exists()

    @pytest.mark.timeout(_HELD_SLOT_SECONDS)
    @pytest.mark.parametrize("outcome", ["passing", "failing", "controller-sigkilled"])
    def test_slots_are_held_while_a_run_lives_and_all_free_after_it_exits(
        self, real_pytest_root: Path, outcome: str
    ) -> None:
        deadline = Deadline.within(_HELD_SLOT_SECONDS)
        tmp_path = real_pytest_root
        pool = WorkerSlotPool(tmp_path, capacity=_REAL_CAPACITY)
        run, _, stderr, pids = launch_pytest(
            tmp_path, tmp_path, outcome, "-n", "1", settings=ProbeSettings(sleep=3, fail=outcome == "failing")
        )
        try:
            wait_for(lambda: bool(worker_pids(pids)) or run.poll() is not None, deadline=deadline)
            assert worker_pids(pids), stderr.read_text(encoding="utf-8")
            with pool.acquire(_REAL_CAPACITY) as remaining:
                assert remaining.workers == _REAL_CAPACITY - 1
            if outcome == "controller-sigkilled":
                run.kill()
            expected = {"passing": 0, "failing": 1, "controller-sigkilled": -9}[outcome]
            assert exit_code(run, stderr, deadline) == expected, stderr.read_text(encoding="utf-8")
            with pool.acquire(_REAL_CAPACITY) as released:
                assert released.workers == _REAL_CAPACITY
        finally:
            kill_group(run)

    @pytest.mark.timeout(60)
    def test_a_run_without_xdist_workers_takes_no_slot(self, real_pytest_root: Path) -> None:
        tmp_path = real_pytest_root
        with WorkerSlotPool(tmp_path, capacity=_REAL_CAPACITY).acquire(_REAL_CAPACITY):
            result = subprocess.run(
                pytest_command("-n", "0", "-q", _BOUNDED_NODE),
                cwd=REPO,
                env=standalone_pytest_env(tmp_path),
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
        assert result.returncode == 0, result.stderr
        assert "; waiting" not in result.stderr

    @pytest.mark.timeout(60)
    def test_a_refused_whole_tree_run_never_waits_for_a_slot(self, real_pytest_root: Path) -> None:
        tmp_path = real_pytest_root
        with WorkerSlotPool(tmp_path, capacity=_REAL_CAPACITY).acquire(_REAL_CAPACITY):
            result = subprocess.run(
                pytest_command("-n", "1", "-q"),
                cwd=REPO,
                env=standalone_pytest_env(tmp_path),
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
        assert result.returncode == 4, result.stderr
        assert "; waiting" not in result.stderr
