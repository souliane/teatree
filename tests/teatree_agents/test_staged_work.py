"""The worker commits a staged change only for a run that writes code, only in the checkout it holds, and reversibly."""

import datetime as dt
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents import staged_work
from teatree.agents.staged_work import TAKE_BACK_FAILED_PREFIX, commit_staged_work
from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.models.worktree_occupancy import task_holder_id
from teatree.utils.git_run import git_env_without_overrides
from teatree.utils.run import run_checked


def _git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false")
    return run_checked(["git", "-C", str(repo), *identity, *args], env=git_env_without_overrides()).stdout.strip()


def _task_on(checkout: Path, phase: str, *, held: bool = True, branch: str = "factory/1-topic") -> Task:
    checkout.mkdir()
    _git(checkout, "init", "-q", "-b", branch)
    for key, value in (("user.name", "t"), ("user.email", "t@example.test"), ("commit.gpgsign", "false")):
        _git(checkout, "config", key, value)
    _git(checkout, "commit", "-q", "--allow-empty", "-m", "base")
    (checkout / "fix.txt").write_text("the fix\n")
    _git(checkout, "add", "fix.txt")
    ticket = Ticket.objects.create()
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
    Worktree.objects.create(
        ticket=ticket,
        repo_path="repo",
        branch="factory/1-topic",
        extra={"worktree_path": str(checkout)},
        occupied_by=task_holder_id(task) if held else "task:0",
        occupied_by_session=task.claimed_by_session,
        occupied_at=timezone.now(),
        occupancy_expires_at=timezone.now() + dt.timedelta(minutes=30),
    )
    return task


class TestTheWorkerCommitsAStagedChange(TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_only_a_run_that_writes_code_has_its_staged_change_committed(self) -> None:
        for phase, commits in (("coding", 1), ("debugging", 1), ("reviewing", 0), ("testing", 0)):
            with self.subTest(phase=phase):
                checkout = self.tmp / phase
                task = _task_on(checkout, phase)

                commit = commit_staged_work(task, {"summary": "fix: the staged fix\nmore"}, phase=phase)

                assert (commit is not None) is bool(commits)
                assert _git(checkout, "rev-list", "--count", "HEAD") == str(1 + commits)
                if commit is not None:
                    assert _git(checkout, "log", "-1", "--format=%s") == "fix: the staged fix"
                    assert commit.sha == _git(checkout, "rev-parse", "HEAD")

    def test_a_checkout_the_task_does_not_hold_is_left_alone(self) -> None:
        task = _task_on(self.tmp / "checkout", "coding", held=False)

        assert commit_staged_work(task, {}, phase="coding") is None
        assert _git(self.tmp / "checkout", "rev-list", "--count", "HEAD") == "1"

    def test_a_held_checkout_with_nothing_staged_is_left_alone(self) -> None:
        task = _task_on(self.tmp / "checkout", "coding")
        _git(self.tmp / "checkout", "reset", "-q")

        assert commit_staged_work(task, {}, phase="coding") is None

    def test_taking_the_commit_back_leaves_the_change_staged_as_the_run_left_it(self) -> None:
        checkout = self.tmp / "checkout"
        commit = commit_staged_work(_task_on(checkout, "coding"), {}, phase="coding")
        assert commit is not None

        assert commit.take_back() == ""

        assert _git(checkout, "rev-parse", "HEAD") == commit.parent
        assert _git(checkout, "diff", "--cached", "--name-only") == "fix.txt"

    def test_a_checkout_that_moved_since_the_commit_is_not_reset(self) -> None:
        checkout = self.tmp / "checkout"
        commit = commit_staged_work(_task_on(checkout, "coding"), {}, phase="coding")
        assert commit is not None
        _git(checkout, "commit", "-q", "--allow-empty", "-m", "a later commit")
        later = _git(checkout, "rev-parse", "HEAD")

        assert commit.take_back().startswith(f"{TAKE_BACK_FAILED_PREFIX}{commit.sha[:12]} ")
        assert _git(checkout, "rev-parse", "HEAD") == later

    def test_a_clone_on_its_default_branch_is_never_committed_in(self) -> None:
        checkout = self.tmp / "checkout"
        task = _task_on(checkout, "coding", branch="main")
        task.ticket.worktrees.update(branch="main")

        assert commit_staged_work(task, {}, phase="coding") is None
        assert _git(checkout, "rev-list", "--count", "HEAD") == "1"

    def test_a_checkout_off_its_ticket_branch_is_never_committed_in(self) -> None:
        checkout = self.tmp / "checkout"
        task = _task_on(checkout, "coding")
        _git(checkout, "checkout", "-q", "-b", "factory/2-another")

        assert commit_staged_work(task, {}, phase="coding") is None
        assert _git(checkout, "rev-list", "--count", "HEAD") == "1"
        assert _git(checkout, "diff", "--cached", "--name-only") == "fix.txt"

    def test_a_commit_that_cannot_be_read_back_is_undone(self) -> None:
        checkout = self.tmp / "checkout"
        task = _task_on(checkout, "coding")
        parent = _git(checkout, "rev-parse", "HEAD")
        strict = staged_work.git_run.run_strict
        reads = [strict, _unreadable]

        def second_head_read_fails(*, repo: str, args: list[str]) -> str:
            return reads.pop(0)(repo=repo, args=args) if args == ["rev-parse", "HEAD"] else strict(repo=repo, args=args)

        with patch.object(staged_work.git_run, "run_strict", second_head_read_fails):
            assert commit_staged_work(task, {}, phase="coding") is None

        assert _git(checkout, "rev-parse", "HEAD") == parent
        assert _git(checkout, "diff", "--cached", "--name-only") == "fix.txt"


def _unreadable(*, repo: str, args: list[str]) -> str:
    del repo, args
    raise OSError
