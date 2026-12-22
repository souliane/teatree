from collections.abc import Callable
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.git_outside_the_lock import settle_reading_git_first
from teatree.core.models.ticket_checkouts import checkout_heads
from teatree.core.models.ticket_worktree_checks import collect_dirty_worktree_paths
from teatree.utils.git_replay import GitFactMissingError
from teatree.utils.run import CommandFailedError, run_checked


class TestSettlingWithGitReadFirst(TestCase):
    @pytest.fixture(autouse=True)
    def _checkout(self, tmp_path: Path) -> None:
        self.repo = tmp_path

    def setUp(self) -> None:
        run_checked(["git", "init", "--initial-branch=main", str(self.repo)])
        ticket = Ticket.objects.create(overlay="test")
        self.task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
        )
        self.task.claim(claimed_by="loop-slot")

    def test_a_save_that_swallows_the_unread_git_fact_is_rolled_back_and_saved_once_with_it(self) -> None:
        answers: list[str] = []

        def save() -> str:
            try:
                answer = run_checked(["git", "rev-parse", "--is-inside-work-tree"], cwd=self.repo).stdout.strip()
            except (GitFactMissingError, CommandFailedError):
                answer = "unknown"
            answers.append(answer)
            TaskAttempt.objects.create(task=self.task, exit_code=0, result={"inside": answer})
            return answer

        assert settle_reading_git_first(self.task, save) == "true"
        assert answers == ["unknown", "true"]
        assert list(TaskAttempt.objects.filter(task=self.task).values_list("result", flat=True)) == [{"inside": "true"}]

    def test_settlement_reads_the_dirty_paths_of_all_checkouts_in_one_batch(self) -> None:
        paths = []
        for index in range(41):
            checkout = self.repo / str(index)
            run_checked(["git", "init", "--initial-branch=main", str(checkout)])
            paths.append(checkout)
            Worktree.objects.create(
                ticket=self.task.ticket, overlay=self.task.ticket.overlay, repo_path=str(checkout), branch="main"
            )
        dirty = paths[-1]
        (dirty / "tracked.txt").write_text("staged\n")
        run_checked(["git", "add", "tracked.txt"], cwd=dirty)

        assert settle_reading_git_first(self.task, lambda: collect_dirty_worktree_paths(self.task.ticket)) == [
            str(dirty)
        ]

    def test_settlement_holds_when_a_present_checkout_has_an_unreadable_status(self) -> None:
        self._record_checkout()
        (self.repo / ".git/index").write_bytes(b"invalid index")

        assert self._settle_checkout_read(collect_dirty_worktree_paths).startswith("git_reads_unsettled:")

    def test_settlement_holds_when_a_present_checkout_has_an_unreadable_head(self) -> None:
        self._record_checkout()

        assert self._settle_checkout_read(checkout_heads).startswith("git_reads_unsettled:")

    def _record_checkout(self) -> None:
        Worktree.objects.create(
            ticket=self.task.ticket, overlay=self.task.ticket.overlay, repo_path=str(self.repo), branch="main"
        )

    def _settle_checkout_read(self, read: Callable[[Ticket], list[str] | tuple[str, ...]]) -> str:
        def save() -> str:
            TaskAttempt.objects.create(task=self.task, exit_code=0)
            read(self.task.ticket)
            return ""

        try:
            return settle_reading_git_first(self.task, save)
        except RuntimeError as exc:
            assert not self.task.attempts.exists()
            return str(exc)
