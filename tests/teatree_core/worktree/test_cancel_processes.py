import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

import pytest

from teatree.core.cleanup.process_table import venue_proc_root
from teatree.core.worktree import cancel_processes
from teatree.core.worktree.cancel_processes import (
    _PIDFD_OPEN,
    StopResult,
    finish_owned_checkout_processes,
    owned_checkout_processes,
    stop_owned_writers,
    stop_recorded_writers,
    wait_for_owned_checkout_processes,
)
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV
from tests._scoped_sleep import sleep_recorded


@dataclass(frozen=True)
class _ProcessSpec:
    pid: int
    parent: int
    marker: bool = False
    writer: bool = False
    command: bytes = b"sleep\0"


def _process(root: Path, checkout: Path, spec: _ProcessSpec) -> None:
    entry = root / str(spec.pid)
    entry.mkdir()
    (entry / "stat").write_text(f"{spec.pid} (test) S {spec.parent} 1 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 1 0 100 0 0\n")
    (entry / "cwd").symlink_to(checkout)
    (entry / "environ").write_bytes(b"T3_DISPATCHED_AGENT=1\0" if spec.marker else b"")
    (entry / "cmdline").write_bytes(spec.command)
    (entry / "fd").mkdir()
    (entry / "fdinfo").mkdir()
    if spec.writer:
        (entry / "fd" / "3").symlink_to(checkout / "changed.txt")
        (entry / "fdinfo" / "3").write_text("flags:\t0100001\n")


def _fake_pidfd(sent: list[int], on_open: Callable[[int], None] | None = None) -> Callable[..., int]:
    def syscall(number: int, target: int, *rest: object) -> int:
        if number == _PIDFD_OPEN:
            if on_open is not None:
                on_open(target)
            return target + 1000
        assert rest[0] == signal.SIGTERM
        sent.append(target)
        return 0

    return syscall


def test_wait_sees_descendants_and_marker_orphans_but_stop_only_signals_descendant_writers() -> None:
    with TemporaryDirectory() as temp:
        root = Path(temp) / "proc"
        checkout = Path(temp) / "checkout"
        root.mkdir()
        checkout.mkdir()
        _process(root, checkout, _ProcessSpec(101, 100, writer=True))
        _process(root, checkout, _ProcessSpec(102, 1, marker=True, writer=True))
        _process(root, checkout, _ProcessSpec(103, 1, writer=True))
        _process(root, checkout, _ProcessSpec(105, 100))
        _process(root, checkout, _ProcessSpec(106, 101, writer=True))
        with (
            patch("teatree.core.worktree.cancel_processes.venue_proc_root", return_value=root),
            patch("teatree.core.worktree.cancel_processes.os.getpid", return_value=100),
            patch("teatree.core.worktree.cancel_processes._syscall", side_effect=_fake_pidfd(send := [])),
            patch("teatree.core.worktree.cancel_processes.os.close"),
            patch("teatree.core.worktree.cancel_processes.os.kill") as kill,
        ):
            assert {process.pid for process in owned_checkout_processes(checkout)} == {101, 102, 105, 106}
            assert stop_owned_writers(checkout) == (101, 106)
        assert send == [1101, 1106]
        kill.assert_not_called()


def test_recheck_after_pidfd_open_refuses_process_that_lost_write_evidence() -> None:
    with TemporaryDirectory() as temp:
        root = Path(temp) / "proc"
        checkout = Path(temp) / "checkout"
        root.mkdir()
        checkout.mkdir()
        _process(root, checkout, _ProcessSpec(101, 100, writer=True))

        def remove_writer(pid: int) -> None:
            (root / str(pid) / "fd" / "3").unlink()

        with (
            patch("teatree.core.worktree.cancel_processes.venue_proc_root", return_value=root),
            patch("teatree.core.worktree.cancel_processes.os.getpid", return_value=100),
            patch(
                "teatree.core.worktree.cancel_processes._syscall", side_effect=_fake_pidfd(send := [], remove_writer)
            ),
            patch("teatree.core.worktree.cancel_processes.os.close"),
        ):
            assert stop_owned_writers(checkout) == ()
        assert send == []


def test_owner_approved_stop_uses_captured_identity_after_runner_exit() -> None:
    with TemporaryDirectory() as temp:
        root = Path(temp) / "proc"
        checkout = Path(temp) / "checkout"
        root.mkdir()
        checkout.mkdir()
        _process(root, checkout, _ProcessSpec(101, 1, writer=True))
        with (
            patch("teatree.core.worktree.cancel_processes.venue_proc_root", return_value=root),
            patch("teatree.core.worktree.cancel_processes.current_pid_namespace", return_value="pid:[1]"),
            patch("teatree.core.worktree.cancel_processes._syscall", side_effect=_fake_pidfd(send := [])),
            patch("teatree.core.worktree.cancel_processes.os.close"),
        ):
            assert stop_recorded_writers(checkout, ((101, 0),), "pid:[1]").stopped == (101,)
            assert stop_recorded_writers(checkout, ((101, 2),), "pid:[1]") == StopResult()
            other = stop_recorded_writers(checkout, ((101, 0),), "pid:[other]")
        assert send == [1101]
        assert other.stopped == ()
        assert "pid:[other]" in other.refused


def test_wait_checks_twice_then_returns_survivors() -> None:
    checkout = Path("/checkout")
    survivor = object()
    with (
        patch("teatree.core.worktree.cancel_processes.owned_checkout_processes", return_value=(survivor,)) as scan,
        sleep_recorded() as sleep,
    ):
        assert wait_for_owned_checkout_processes(checkout, beat_seconds=0.01) == (survivor,)
    assert scan.call_count == 3
    assert sleep.call_count == 2


@pytest.mark.parametrize("ignore_term", [False, True])
@pytest.mark.skipif(sys.platform != "linux" or venue_proc_root() is None, reason="needs a Linux /proc and pidfd")
def test_finished_run_ends_its_marked_test_process_before_releasing_checkout(
    tmp_path: Path, *, ignore_term: bool
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    code = "import time; print('ready', flush=True); time.sleep(60)"
    if ignore_term:
        code = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " + code
    child = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=checkout,
        env={**os.environ, DISPATCHED_AGENT_ENV: "1"},
        stdout=subprocess.PIPE,
    )
    assert child.stdout is not None
    assert child.stdout.readline() == b"ready\n"
    try:
        assert finish_owned_checkout_processes(checkout, beat_seconds=0.01) == ()
        assert child.wait(timeout=10) == -(signal.SIGKILL if ignore_term else signal.SIGTERM)
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate()


@pytest.mark.skipif(sys.platform != "linux" or venue_proc_root() is None, reason="needs a Linux /proc and pidfd")
def test_exit_stops_child_when_its_writer_flag_changes_during_identity_check(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    code = """
import sys
handle = open('partial.txt', 'w')
print('ready', flush=True)
for _ in sys.stdin:
    if handle is None:
        handle = open('partial.txt', 'w')
    else:
        handle.close()
        handle = None
    print('toggled', flush=True)
"""
    child = subprocess.Popen([sys.executable, "-c", code], cwd=checkout, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert child.stdin is not None
    assert child.stdout is not None
    assert child.stdout.readline() == b"ready\n"
    assert owned_checkout_processes(checkout)[0].writer
    syscall = cancel_processes._syscall

    def toggle_before_pidfd_open(number: int, *args: int | None) -> int:
        if number == _PIDFD_OPEN:
            child.stdin.write(b"toggle\n")
            child.stdin.flush()
            assert child.stdout.readline() == b"toggled\n"
        return syscall(number, *args)

    try:
        with patch.object(cancel_processes, "_syscall", side_effect=toggle_before_pidfd_open):
            assert finish_owned_checkout_processes(checkout, beat_seconds=0.01) == ()
        assert child.wait(timeout=10) == -signal.SIGTERM
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate()


def _writer_in(cwd: Path) -> subprocess.Popen[bytes]:
    holds_a_write = "import time; handle = open('partial.txt', 'w'); print('ready', flush=True); time.sleep(60)"
    process = subprocess.Popen([sys.executable, "-c", holds_a_write], cwd=cwd, stdout=subprocess.PIPE)
    assert process.stdout is not None
    assert process.stdout.readline() == b"ready\n"
    return process


@pytest.mark.skipif(sys.platform != "linux" or venue_proc_root() is None, reason="needs a Linux /proc and pidfd")
def test_a_real_child_writing_its_checkout_gets_sigterm_through_its_pidfd(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    child, sibling = _writer_in(checkout), _writer_in(tmp_path)
    try:
        assert [process.pid for process in owned_checkout_processes(checkout)] == [child.pid]
        with patch("teatree.core.worktree.cancel_processes.os.kill") as kill:
            assert stop_owned_writers(checkout) == (child.pid,)
        assert child.wait(timeout=10) == -signal.SIGTERM
        assert sibling.poll() is None
        kill.assert_not_called()
    finally:
        for process in (child, sibling):
            process.kill()
            process.communicate()


_WORKER = 100


@dataclass(frozen=True)
class _Box:
    """A worker's home, clone root and own cwd under one resolved temp dir, with a fake process table."""

    proc: Path
    home: Path
    workspace: Path
    worker_cwd: Path

    @property
    def run_checkout(self) -> Path:
        return self.workspace / "t3-workspaces" / "overlay" / "ticket-a" / "repo"

    @property
    def sibling_checkout(self) -> Path:
        return self.workspace / "t3-workspaces" / "overlay" / "ticket-b" / "repo"


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Box:
    base = tmp_path.resolve()
    built = _Box(proc=base / "proc", home=base / "home", workspace=base / "home" / "workspace", worker_cwd=base / "cwd")
    for directory in (built.proc, built.workspace, built.worker_cwd, built.run_checkout, built.sibling_checkout):
        directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(built.home))
    monkeypatch.setenv("T3_WORKSPACE_DIR", str(built.workspace))
    monkeypatch.chdir(built.worker_cwd)
    return built


@contextmanager
def _signals_on(box: _Box) -> Iterator[list[tuple[int, int]]]:
    """The fake venue: every signalled process exits at once, and each (pid, signal) is recorded."""
    sent: list[tuple[int, int]] = []

    def syscall(number: int, target: int, *rest: object) -> int:
        if number == _PIDFD_OPEN:
            return target + 1000
        pid = target - 1000
        sent.append((pid, int(cast("int", rest[0]))))
        shutil.rmtree(box.proc / str(pid))
        return 0

    with (
        patch("teatree.core.worktree.cancel_processes.venue_proc_root", return_value=box.proc),
        patch("teatree.core.worktree.cancel_processes.current_pid_namespace", return_value="pid:[1]"),
        patch("teatree.core.worktree.cancel_processes.os.getpid", return_value=_WORKER),
        patch("teatree.core.worktree.cancel_processes._syscall", side_effect=syscall),
        patch("teatree.core.worktree.cancel_processes.os.close"),
    ):
        yield sent


def test_finish_owned_checkout_processes_never_signals_a_sibling_run_under_a_parent_checkout(box: _Box) -> None:
    _process(box.proc, box.sibling_checkout, _ProcessSpec(201, _WORKER, writer=True))
    _process(box.proc, box.home, _ProcessSpec(202, _WORKER, command=b"t3\0mcp\0serve\0"))
    _process(box.proc, box.workspace / "billingapi", _ProcessSpec(203, 1, marker=True, writer=True))
    with _signals_on(box) as sent:
        assert finish_owned_checkout_processes(box.home, beat_seconds=0) == ()
    assert sent == []
    assert sorted(entry.name for entry in box.proc.iterdir()) == ["201", "202", "203"]


def test_finish_owned_checkout_processes_never_resolves_an_empty_worktree_path_to_the_callers_cwd(box: _Box) -> None:
    _process(box.proc, box.worker_cwd / "loop-tick", _ProcessSpec(201, _WORKER, writer=True))
    with _signals_on(box) as sent:
        assert finish_owned_checkout_processes(Path(), beat_seconds=0) == ()
    assert sent == []


@pytest.mark.parametrize(
    "container",
    ["home", "clone_root", "worktree_base", "filesystem_root", "the_callers_cwd"],
)
def test_finish_owned_checkout_processes_refuses_a_path_that_holds_other_runs(box: _Box, container: str) -> None:
    checkout = {
        "home": box.home,
        "clone_root": box.workspace,
        "worktree_base": box.workspace / "t3-workspaces",
        "filesystem_root": Path("/"),
        "the_callers_cwd": box.worker_cwd,
    }[container]
    _process(box.proc, box.sibling_checkout, _ProcessSpec(201, _WORKER, writer=True))
    _process(box.proc, box.worker_cwd, _ProcessSpec(202, _WORKER, marker=True))
    with _signals_on(box) as sent:
        assert finish_owned_checkout_processes(checkout, beat_seconds=0) == ()
    assert sent == []


def test_finish_owned_checkout_processes_still_ends_an_orphan_inside_the_runs_own_checkout(box: _Box) -> None:
    _process(box.proc, box.run_checkout / "src", _ProcessSpec(201, _WORKER, writer=True))
    _process(box.proc, box.run_checkout, _ProcessSpec(202, 1, marker=True))
    _process(box.proc, box.sibling_checkout, _ProcessSpec(203, _WORKER, writer=True))
    with _signals_on(box) as sent:
        assert finish_owned_checkout_processes(box.run_checkout, beat_seconds=0) == ()
    assert sent == [(201, signal.SIGTERM), (202, signal.SIGTERM)]
    assert [entry.name for entry in box.proc.iterdir()] == ["203"]


def test_owner_and_cancel_stops_never_signal_under_the_home_directory(box: _Box) -> None:
    _process(box.proc, box.sibling_checkout, _ProcessSpec(201, _WORKER, writer=True))
    with _signals_on(box) as sent:
        assert stop_owned_writers(box.home) == ()
        refused = stop_recorded_writers(box.home, ((201, 0),), "pid:[1]")
    assert sent == []
    assert refused.stopped == ()
    assert str(box.home) in refused.refused
