"""The replay sweep reads git outside its write transactions, and each of those stays short."""

import subprocess
import time
import traceback
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import transaction

from teatree.core import managers_task_sweeps
from teatree.core.modelkit.git_observations import GIT_OBSERVATIONS_KEY, HEAD_OBSERVATION, head_at
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models import Task, Ticket
from teatree.core.review.review_skill_diff import ReviewSkillDiff
from teatree.core.worktree.recovery_sweeps import run_boot_sweeps
from teatree.utils.git_replay import GitFactMissingError, asked, replay_round
from tests._git_repo import make_git_repo, run_git
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = [pytest.mark.django_db, pytest.mark.timeout(300)]

HELD_TICKETS = 60
BATCH_TICKETS = 5
#: A steady sweep goes through the backlog this often, each time in batches.
BACKLOG_PASSES = 3
WRITE_LOCK_BOUND_SECONDS = 2.0
#: One checkout serves every ticket here, so a steady sweep has at most its refresh batch to read.
STEADY_GIT_CALLS = 20
SETTLING_SECONDS = 600.0


@dataclass
class SweepWatch:
    subprocesses: int = 0
    subprocesses_in_a_transaction: list[str] = field(default_factory=list)
    transactions: list[float] = field(default_factory=list)


@contextmanager
def watched_sweep() -> Generator[SweepWatch]:
    """Count every subprocess, name the ones started inside a transaction, and time each outermost transaction.

    Transactions are counted from here on, so the one the test itself runs in is not one of them.
    """
    watch = SweepWatch()
    real_popen = subprocess.Popen
    real_enter, real_exit = transaction.Atomic.__enter__, transaction.Atomic.__exit__
    opened: list[float] = []

    class WatchedPopen(real_popen):  # type: ignore[type-arg]
        def __init__(self, args: object, *rest: object, **kwargs: object) -> None:
            watch.subprocesses += 1
            if opened:
                callers = [
                    f"{frame.name}:{frame.lineno}"
                    for frame in traceback.extract_stack()
                    if "/teatree/" in frame.filename
                ]
                watch.subprocesses_in_a_transaction.append(f"{args} from {' > '.join(callers[-8:])}")
            super().__init__(args, *rest, **kwargs)  # type: ignore[arg-type]

    def enter(self: transaction.Atomic) -> None:
        real_enter(self)
        opened.append(time.monotonic())

    def leave(self: transaction.Atomic, *exc: object) -> None:
        real_exit(self, *exc)
        started = opened.pop()
        if not opened:
            watch.transactions.append(time.monotonic() - started)

    with (
        patch.object(subprocess, "Popen", WatchedPopen),
        patch.object(transaction.Atomic, "__enter__", enter),
        patch.object(transaction.Atomic, "__exit__", leave),
    ):
        yield watch


def _held_ticket(repo: Path, reviewed_sha: str, *, number: int = 5076) -> Ticket:
    ticket = author_ticket(state=Ticket.State.TESTED, issue_url=f"https://github.com/souliane/teatree/issues/{number}")
    WorktreeFactory(ticket=ticket, extra={"worktree_path": str(repo)})
    completed_self_review(ticket, "hold", reviewed_sha=reviewed_sha)
    return ticket


def _two_checkout_ticket(first: Path, second: Path, reviewed_sha: str, *, number: int = 5077) -> Ticket:
    ticket = author_ticket(state=Ticket.State.TESTED, issue_url=f"https://github.com/souliane/teatree/issues/{number}")
    WorktreeFactory(ticket=ticket, repo_path="souliane/teatree", extra={"worktree_path": str(first)})
    WorktreeFactory(ticket=ticket, repo_path="souliane/teatree-docs", extra={"worktree_path": str(second)})
    completed_self_review(ticket, "hold", reviewed_sha=reviewed_sha)
    return ticket


def _reworks(ticket: Ticket) -> int:
    return Task.objects.filter(ticket=ticket, phase__in=phase_spellings("coding")).count()


def _settle(sweeps: int) -> None:
    """Run *sweeps* with time to read every fact, so a loaded host still reaches the steady state a test measures."""
    with (
        patch.object(managers_task_sweeps, "REPLAY_GIT_SECONDS", SETTLING_SECONDS),
        patch.object(managers_task_sweeps, "REPLAY_BATCH_SECONDS", SETTLING_SECONDS),
    ):
        for _ in range(sweeps):
            run_boot_sweeps()


class TestTheReplayReadsGitBetweenItsTransactions:
    def test_a_review_diff_is_replayed_without_writing_it_to_the_ticket(self, tmp_path: Path) -> None:
        repo = make_git_repo(tmp_path / "wt")
        head = run_git(repo, "rev-parse", "HEAD")
        ticket = _held_ticket(repo, head)
        sweep = managers_task_sweeps._ReplaySweep(Task.objects.all())
        diff = ReviewSkillDiff("org/repo", head, frozenset({"app.py"}))
        with replay_round(sweep.git), pytest.raises(GitFactMissingError):
            head_at(str(repo))
        with replay_round(sweep.git), pytest.raises(GitFactMissingError):
            asked("review-diff", lambda: diff)

        sweep.git.read_missing(now="t1", out_of_time=lambda: False)
        with replay_round(sweep.git):
            assert head_at(str(repo)) == head
            assert asked("review-diff", lambda: pytest.fail("read again")) is diff
        sweep.keys[ticket.pk] = sweep.git.used.copy()
        sweep._store_observations()

        ticket.refresh_from_db()
        assert ticket.extra[GIT_OBSERVATIONS_KEY] == {f"{HEAD_OBSERVATION}{repo}": [head, "t1"]}

    def test_the_sweep_starts_no_subprocess_inside_a_transaction(self, tmp_path: Path) -> None:
        repo = make_git_repo(tmp_path / "wt")
        ticket = _held_ticket(repo, run_git(repo, "rev-parse", "HEAD"))

        with watched_sweep() as watch:
            run_boot_sweeps()
            run_boot_sweeps()

        assert watch.subprocesses_in_a_transaction == []
        assert watch.subprocesses >= 1
        assert _reworks(ticket) == 1

    def test_a_head_moved_by_hand_is_still_re_tested_by_the_sweep(self, tmp_path: Path) -> None:
        repo = make_git_repo(tmp_path / "wt")
        ticket = _held_ticket(repo, run_git(repo, "rev-parse", "HEAD"))
        run_boot_sweeps()
        run_git(repo, "commit", "-q", "--allow-empty", "-m", "a fix made by hand")

        with watched_sweep() as watch:
            run_boot_sweeps()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        # The transition that fires still runs its own preflight in its transaction; the head read does not.
        assert [
            call for call in watch.subprocesses_in_a_transaction if "head_at" in call or "has_commit_at" in call
        ] == []

    def test_a_backlog_of_held_reviews_keeps_each_transaction_short_and_git_bounded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(managers_task_sweeps, "REPLAY_BATCH_TICKETS", BATCH_TICKETS)
        repo = make_git_repo(tmp_path / "wt")
        reviewed = run_git(repo, "rev-parse", "HEAD")
        tickets = [_held_ticket(repo, reviewed, number=6000 + index) for index in range(HELD_TICKETS)]
        run_boot_sweeps()

        with watched_sweep() as watch:
            run_boot_sweeps()

        assert len(watch.transactions) >= BACKLOG_PASSES * HELD_TICKETS // BATCH_TICKETS
        assert managers_task_sweeps.REPLAY_BATCH_SECONDS < WRITE_LOCK_BOUND_SECONDS
        assert max(watch.transactions) < WRITE_LOCK_BOUND_SECONDS
        assert watch.subprocesses_in_a_transaction == []
        assert watch.subprocesses <= STEADY_GIT_CALLS
        assert [_reworks(ticket) for ticket in tickets] == [1] * HELD_TICKETS


class TestACommitNotFoundIsLookedForAgain:
    def test_a_reviewed_commit_fetched_later_into_the_second_checkout_supersedes_the_hold(self, tmp_path: Path) -> None:
        source = make_git_repo(tmp_path / "source")
        first = make_git_repo(tmp_path / "first")
        second = make_git_repo(tmp_path / "second")
        run_git(source, "commit", "-q", "--allow-empty", "-m", "the reviewed change")
        reviewed = run_git(source, "rev-parse", "HEAD")
        ticket = _two_checkout_ticket(first, second, reviewed)
        run_boot_sweeps()
        run_boot_sweeps()
        ticket.refresh_from_db()
        assert (ticket.state, _reworks(ticket)) == (Ticket.State.TESTED, 1)

        run_git(second, "fetch", "-q", str(source), "HEAD")
        run_git(second, "reset", "-q", "--hard", reviewed)
        run_git(second, "commit", "-q", "--allow-empty", "-m", "a fix on top of the reviewed change")
        for _ in range(3):
            run_boot_sweeps()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert Task.objects.filter(ticket=ticket, status=Task.Status.FAILED, phase__in=phase_spellings("coding"))

    def test_commits_not_found_in_two_checkouts_keep_a_steady_sweep_git_bounded(self, tmp_path: Path) -> None:
        first = make_git_repo(tmp_path / "first")
        second = make_git_repo(tmp_path / "second")
        tickets = [_two_checkout_ticket(first, second, f"{index:040x}", number=7000 + index) for index in range(1, 21)]
        _settle(sweeps=2)

        with watched_sweep() as watch:
            run_boot_sweeps()

        assert watch.subprocesses_in_a_transaction == []
        assert watch.subprocesses <= STEADY_GIT_CALLS
        assert [_reworks(ticket) for ticket in tickets] == [1] * len(tickets)
