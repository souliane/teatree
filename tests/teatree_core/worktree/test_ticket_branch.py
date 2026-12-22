"""Every phase of an author ticket runs on the branch the ticket's worktree row names, so a review grades its head."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from django.test import TestCase

from teatree.core.models import Task, Ticket
from teatree.core.models.worktree_occupancy import WorktreeOccupiedError
from teatree.core.worktree.checkout_fence import verify_task_checkout
from teatree.core.worktree.occupancy import acquire, occupy_ticket_checkout, task_holder_id
from teatree.core.worktree.ticket_branch import off_ticket_branch
from teatree.utils.git import run_strict
from tests.factories import TaskFactory, TicketFactory, WorktreeFactory
from tests.teatree_core.models._shared import _init_repo_with_branch


class TicketBranchTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.checkout = Path(temporary.name) / "checkout"
        _init_repo_with_branch(self.checkout, branch="feature", commits_ahead=1)
        self.ticket = TicketFactory(role=Ticket.Role.AUTHOR)
        WorktreeFactory(ticket=self.ticket, branch="feature", extra={"worktree_path": str(self.checkout)})

    def _git(self, *args: str) -> str:
        return run_strict(repo=str(self.checkout), args=["-c", "user.name=t", "-c", "user.email=t@t", *args]).strip()

    def _left_on_another_branch(self) -> str:
        self._git("switch", "--quiet", "-c", "fold")
        (self.checkout / "fold.txt").write_text("another ticket's work\n")
        self._git("add", "fold.txt")
        self._git("commit", "--quiet", "-m", "work of the other branch")
        return self._git("rev-parse", "HEAD")

    def _verify(self, phase: str) -> None:
        task = TaskFactory(ticket=self.ticket, phase=phase)
        with occupy_ticket_checkout(self.ticket, holder=task_holder_id(task), holder_session=task.claimed_by_session):
            verify_task_checkout(task, str(self.checkout))
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

    def test_a_check_that_does_not_hold_the_checkout_never_switches_it(self) -> None:
        self._left_on_another_branch()
        task = TaskFactory(ticket=self.ticket, phase="coding")

        verify_task_checkout(task, str(self.checkout))

        assert self._git("symbolic-ref", "--short", "HEAD") == "fold"

    def test_a_checkout_another_ticket_holds_at_the_same_path_is_never_switched(self) -> None:
        self._left_on_another_branch()
        other = WorktreeFactory(ticket=TicketFactory(), branch="fold", extra={"worktree_path": str(self.checkout)})
        acquire(other, holder="another-run", holder_session="")

        with pytest.raises(WorktreeOccupiedError):
            self._verify("reviewing")

        assert self._git("symbolic-ref", "--short", "HEAD") == "fold"

    def test_a_clean_checkout_left_on_another_branch_returns_to_the_tickets_branch_for_every_phase(self) -> None:
        for phase in ("coding", "testing", "reviewing"):
            with self.subTest(phase=phase):
                foreign_head = self._left_on_another_branch()

                self._verify(phase)

                assert self._git("symbolic-ref", "--short", "HEAD") == "feature"
                assert self._git("rev-parse", "HEAD") == self._git("rev-parse", "refs/heads/feature")
                assert self._git("rev-parse", "refs/heads/fold") == foreign_head
                self._git("branch", "--quiet", "-D", "fold")

    def test_uncommitted_work_on_the_other_branch_is_left_where_it_is_and_the_mismatch_is_named(self) -> None:
        self._left_on_another_branch()
        (self.checkout / "draft.txt").write_text("not committed\n")

        self._verify("reviewing")

        assert self._git("symbolic-ref", "--short", "HEAD") == "fold"
        assert off_ticket_branch(self.ticket, str(self.checkout)) == ("feature", "fold")

    def test_control_a_checkout_on_its_own_branch_a_detached_head_and_a_reviewer_ticket_are_untouched(self) -> None:
        self._verify("reviewing")
        assert self._git("symbolic-ref", "--short", "HEAD") == "feature"
        assert off_ticket_branch(self.ticket, str(self.checkout)) is None

        self._git("switch", "--quiet", "--detach", "main")
        self._verify("reviewing")
        assert self._git("rev-parse", "HEAD") == self._git("rev-parse", "refs/heads/main")
        assert off_ticket_branch(self.ticket, str(self.checkout)) is None

        Ticket.objects.filter(pk=self.ticket.pk).update(role=Ticket.Role.REVIEWER)
        self.ticket.refresh_from_db()
        self._left_on_another_branch()
        self._verify("reviewing")
        assert self._git("symbolic-ref", "--short", "HEAD") == "fold"

    def test_a_ticket_branch_the_clone_does_not_hold_leaves_the_checkout_alone(self) -> None:
        self._left_on_another_branch()
        self._git("branch", "--quiet", "-D", "feature")

        self._verify("coding")

        assert self._git("symbolic-ref", "--short", "HEAD") == "fold"
