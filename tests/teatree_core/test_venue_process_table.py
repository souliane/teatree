"""A containerised worker with no host process table is dispatched on its ticket's checkout."""

import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teatree.agents import runner
from teatree.core.cleanup import process_table
from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.worktree.checkout_fence import claim_task_checkout_or_park

pytestmark = pytest.mark.django_db

THIS_PROCESS = str(2**22 + 1)
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, env=GIT_ENV, capture_output=True)


def _pristine_checkout(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "--initial-branch=main")
    (path / "README.md").write_text("seed\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "seed")
    _git(path, "checkout", "-b", "feature")
    return path


def _commit_work(checkout: Path) -> None:
    (checkout / "work.txt").write_text("the agent's work\n")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")


def _venue_table(root: Path, *, working_in: Path) -> Path:
    other = root / "1"
    other.mkdir(parents=True)
    (other / "cwd").symlink_to(working_in)
    (other / "exe").symlink_to(working_in / "bin" / "process")
    (root / THIS_PROCESS / "fd").mkdir(parents=True)
    (root / "self").symlink_to(THIS_PROCESS)
    return root


@contextmanager
def _container_without_host_proc(tmp_path: Path, *, venue_process_in: Path | None = None) -> Generator[Path]:
    tmp_path.mkdir(exist_ok=True)
    marker = tmp_path / ".dockerenv"
    marker.touch()
    venue = _venue_table(tmp_path / "proc", working_in=venue_process_in or tmp_path / "elsewhere")
    with (
        patch.object(process_table, "_HOST_PROC_ROOT", tmp_path / "host-proc"),
        patch.object(process_table, "_OWN_PROC_ROOT", venue),
        patch.object(process_table, "_CONTAINER_MARKERS", (marker,)),
    ):
        yield venue


@pytest.fixture
def coding_task(tmp_path: Path) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://gitlab.com/example/repo/-/work_items/17")
    checkout = _pristine_checkout(tmp_path / "checkout")
    Worktree.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo_path="example-factory",
        branch="feature",
        extra={"worktree_path": str(checkout)},
    )
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")


def _dispatch_worktree(task: Task) -> Worktree:
    return Worktree.objects.get(ticket=task.ticket, repo_path="example-factory")


def _checkout(task: Task) -> Path:
    return Path(_dispatch_worktree(task).worktree_path)


def _claimed(task: Task) -> Task:
    Task.objects.filter(pk=task.pk).update(
        status=Task.Status.CLAIMED, claimed_by="worker-A", claimed_by_session="session-A"
    )
    return Task.objects.get(pk=task.pk)


def _run_in_container(tmp_path: Path, task: Task) -> None:
    checkout = _checkout(task)

    def harness(*_: object, **__: object) -> TaskAttempt:
        _commit_work(checkout)
        message = "the harness ended the run"
        raise RuntimeError(message)

    with (
        _container_without_host_proc(tmp_path / "venue"),
        patch.object(runner, "_run_agent", side_effect=harness),
        patch.object(runner, "settle_cancelled_checkout"),
        patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", return_value=()),
        pytest.raises(RuntimeError, match="the harness ended the run"),
    ):
        runner.run_agent(task, phase="coding", overlay_skill_metadata=MagicMock())


class TestVenueProcessTable:
    def test_a_containerised_worker_with_no_host_process_table_is_dispatched(
        self, tmp_path: Path, coding_task: Task
    ) -> None:
        with _container_without_host_proc(tmp_path / "venue"):
            assert not process_table.read_process_table(exclude_ancestors=True).usable
            parked = claim_task_checkout_or_park(coding_task)

        assert parked is None
        assert "attested_state" not in _dispatch_worktree(coding_task).get_extra()

    def test_the_next_phase_is_admitted_on_unpushed_commits_this_tickets_run_left(
        self, tmp_path: Path, coding_task: Task
    ) -> None:
        _run_in_container(tmp_path, _claimed(coding_task))

        testing = Task.objects.create(ticket=coding_task.ticket, session=coding_task.session, phase="testing")
        with _container_without_host_proc(tmp_path / "next"):
            assert claim_task_checkout_or_park(testing) is None

    def test_a_containerised_worker_that_mounts_the_host_process_table_may_evict_what_no_process_holds(
        self,
        tmp_path: Path,
    ) -> None:
        checkout = tmp_path / "checkout"
        elsewhere = tmp_path / "elsewhere"
        with _container_without_host_proc(tmp_path / "venue") as venue:
            blind = process_table.read_process_table()
            host = _venue_table(tmp_path / "host-proc", working_in=checkout)
            with patch.object(process_table, "_HOST_PROC_ROOT", host):
                sighted = process_table.read_process_table()

        assert venue.is_dir()
        assert blind.eviction_refuse_reason()
        assert sighted.eviction_refuse_reason() == ""
        assert sighted.holds(checkout)
        assert not sighted.holds(elsewhere)
