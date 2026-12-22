"""The parts of a split ticket are merged into the one ticket branch once all are done, or reported and left alone."""

import os
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase
from django.utils import timezone

from teatree.core.factory.halted_retries import stuck_ticket_halt_signals
from teatree.core.models import Task, TaskAttempt, TaskPart, Ticket, Worktree
from teatree.core.models.worktree_occupancy import WorktreeOccupiedError, acquire
from teatree.core.task_parts import integrate
from teatree.core.task_parts.errors import TaskPartError
from teatree.loop.stuck_ticket_redispatch import redispatch_stuck_tickets
from teatree.utils.git_worktree_query import list_worktrees
from tests._git_repo import git_identity_env, run_git
from tests._write_window_io import in_window_io
from tests.teatree_core.task_parts._parts_kit import TICKET_BRANCH, PartedTicket, build_ticket, part_task, split

THREE = ("api=src/api/**", "ui=src/ui/**", "docs=docs/**")
EDITS = {
    "api": ("src/api/handler.py", "def handle():\n    return 'api v2'\n"),
    "ui": ("src/ui/page.py", "def render():\n    return 'ui v2'\n"),
    "docs": ("docs/guide.md", "# guide v2\n"),
}


def _commit_in(checkout: Path, path: str, text: str) -> None:
    (checkout / path).write_text(text)
    run_git(checkout, "add", "-A")
    run_git(checkout, "commit", "-q", "-m", f"edit {path}")


def _integrate(parted: PartedTicket) -> tuple[int, str]:
    err = StringIO()
    code = 0
    try:
        call_command("tasks", "integrate", str(parted.ticket.pk), stderr=err)
    except (SystemExit, CommandError) as refused:
        code = int(refused.code or 0) if isinstance(refused, SystemExit) else 1
        err.write(str(refused))
    return code, err.getvalue()


class IntegrateTests(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, git_identity_env()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parted: PartedTicket = build_ticket(Path(temporary.name))
        split(self.parted, *THREE)

    def _work(self, name: str) -> None:
        path, text = EDITS[name]
        _commit_in(self.parted.part_checkout(name), path, text)

    def _finish(self, name: str) -> Task:
        self._work(name)
        task = part_task(self.parted, name)
        task.claim(claimed_by=f"worker-{name}")
        task.complete()
        return task

    def _ticket(self) -> Ticket:
        ticket = self.parted.ticket
        ticket.refresh_from_db()
        return ticket

    def _heads(self) -> str:
        return run_git(self.parted.checkout, "rev-parse", "HEAD")

    def test_the_ticket_waits_until_the_last_part_is_done_then_holds_all_three_on_its_one_branch(self) -> None:
        self._finish("api")
        self._finish("ui")

        assert self._ticket().state == Ticket.State.PLAN_RECORDED
        assert self._heads() == self.parted.base_sha
        assert not Task.objects.filter(phase="testing").exists()

        last = self._finish("docs")

        assert self._ticket().state == Ticket.State.CODED
        for path, text in EDITS.values():
            assert (self.parted.checkout / path).read_text() == text
        assert run_git(self.parted.checkout, "branch", "--format=%(refname:short)").splitlines() == sorted(
            ["main", TICKET_BRANCH]
        )
        assert [self.parted.part_checkout(name).exists() for name in EDITS] == [False, False, False]
        assert Worktree.objects.filter(ticket=self.parted.ticket).count() == 1
        assert all(part.integrated_at is not None for part in TaskPart.objects.filter(ticket=self.parted.ticket))
        [testing] = Task.objects.filter(ticket=self.parted.ticket, phase="testing")
        assert (testing.status, testing.parent_task_id) == (Task.Status.PENDING, last.pk)

    def test_a_part_that_changed_a_file_it_does_not_own_is_reported_and_nothing_is_merged(self) -> None:
        self._finish("api")
        _commit_in(self.parted.part_checkout("ui"), "shared/config.py", "SETTING = 2\n")
        self._finish("ui")
        self._finish("docs")
        before = self._heads()

        assert self._ticket().state == Ticket.State.PLAN_RECORDED
        code, err = _integrate(self.parted)

        assert code == 1
        assert "part ui changed files it does not own: shared/config.py" in err
        assert "the parts cannot be merged" in self._ticket().extra["stuck_halt"]["reason"]
        assert self._heads() == before
        assert (self.parted.checkout / "shared/config.py").read_text() == "SETTING = 1\n"
        assert (self.parted.checkout / "src/api/handler.py").read_text() == "def handle():\n    return 'api'\n"
        assert all(self.parted.part_checkout(name).exists() for name in EDITS)
        assert all(part.integrated_at is None for part in TaskPart.objects.filter(ticket=self.parted.ticket))

    def test_a_part_that_collides_on_the_ticket_branch_is_reported_and_the_earlier_merges_are_taken_back(self) -> None:
        _commit_in(self.parted.checkout, "src/ui/page.py", "def render():\n    return 'moved on'\n")
        moved = self._heads()
        self._finish("api")
        self._finish("ui")
        self._finish("docs")

        code, err = _integrate(self.parted)

        assert code == 1
        assert "part ui collides with the parts api, docs or the ticket branch on src/ui/page.py" in err
        assert self._heads() == moved
        assert (self.parted.checkout / "src/api/handler.py").read_text() == "def handle():\n    return 'api'\n"
        assert (self.parted.checkout / "docs/guide.md").read_text() == "# guide\n"
        assert run_git(self.parted.checkout, "status", "--porcelain") == ""
        assert run_git(self.parted.checkout, "rev-parse", self.parted.part_branch("ui"))

    def test_a_failed_part_is_retried_alone_and_the_finished_parts_are_not_built_again(self) -> None:
        self._finish("api")
        self._finish("ui")
        self._work("docs")
        docs = part_task(self.parted, "docs")
        docs.claim(claimed_by="worker-docs")
        docs.fail_claimed(reason="the harness died")
        tasks_before = list(Task.objects.order_by("pk").values_list("pk", "status"))

        assert self._ticket().state == Ticket.State.PLAN_RECORDED
        assert self.parted.part_checkout("api").exists()

        docs.refresh_from_db()
        docs.reopen()
        docs.claim(claimed_by="worker-docs-2")
        docs.complete()

        assert self._ticket().state == Ticket.State.CODED
        assert Task.objects.filter(phase="coding").count() == 3
        assert [pk for pk, _ in tasks_before] == list(
            Task.objects.filter(phase="coding").order_by("pk").values_list("pk", flat=True)
        )
        for path, text in EDITS.values():
            assert (self.parted.checkout / path).read_text() == text

    def test_the_verb_refuses_while_a_part_is_still_working_and_integrates_once_they_are_all_done(self) -> None:
        self._finish("api")
        self._finish("ui")

        code, err = _integrate(self.parted)

        assert code == 1
        assert "docs" in err
        assert self._ticket().state == Ticket.State.PLAN_RECORDED

    def test_the_verb_integrates_once_the_offending_commit_is_taken_out_and_moves_the_ticket_on(self) -> None:
        self._finish("api")
        _commit_in(self.parted.part_checkout("ui"), "shared/config.py", "SETTING = 2\n")
        self._finish("ui")
        self._finish("docs")
        assert _integrate(self.parted)[0] == 1

        run_git(self.parted.part_checkout("ui"), "reset", "-q", "--hard", "HEAD~2")
        _commit_in(self.parted.part_checkout("ui"), *EDITS["ui"])
        code, err = _integrate(self.parted)

        assert (code, err) == (0, "")
        assert self._ticket().state == Ticket.State.CODED
        for path, text in EDITS.values():
            assert (self.parted.checkout / path).read_text() == text

    def test_the_verb_moves_the_ticket_on_with_no_io_in_a_write_window(self) -> None:
        self._finish("api")
        _commit_in(self.parted.part_checkout("ui"), "shared/config.py", "SETTING = 2\n")
        self._finish("ui")
        self._finish("docs")
        run_git(self.parted.part_checkout("ui"), "reset", "-q", "--hard", "HEAD~2")
        _commit_in(self.parted.part_checkout("ui"), *EDITS["ui"])

        with in_window_io() as attempted:
            code, err = _integrate(self.parted)

        assert (code, err) == (0, "")
        assert attempted == []
        assert self._ticket().state == Ticket.State.CODED

    def test_a_checkout_git_cannot_read_holds_the_ticket_with_its_reason_and_the_next_pass_moves_it_on(self) -> None:
        self._finish("api")
        _commit_in(self.parted.part_checkout("ui"), "shared/config.py", "SETTING = 2\n")
        self._finish("ui")
        self._finish("docs")
        run_git(self.parted.part_checkout("ui"), "reset", "-q", "--hard", "HEAD~2")
        _commit_in(self.parted.part_checkout("ui"), *EDITS["ui"])
        unreadable = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sibling = Worktree.objects.create(
            ticket=self.parted.ticket, repo_path="sibling", branch="x", extra={"worktree_path": str(unreadable)}
        )

        code, err = _integrate(self.parted)

        assert code == 1
        assert f"The parts are merged and ticket {self.parted.ticket.pk} waits to move on" in err
        assert str(unreadable) in err
        assert not TaskPart.objects.open_for(self.parted.ticket).exists()
        held = self._ticket()
        assert held.state == Ticket.State.PLAN_RECORDED
        assert str(unreadable) in held.extra["stuck_halt"]["reason"]

        sibling.delete()
        assert Task.objects.replay_orphaned_transitions() == 1
        assert self._ticket().state == Ticket.State.CODED

    def test_a_hand_recorded_last_part_leaves_no_halt_on_health_once_the_ticket_moved_on(self) -> None:
        self._finish("api")
        _commit_in(self.parted.part_checkout("ui"), "shared/config.py", "SETTING = 2\n")
        self._finish("ui")
        self._work("docs")
        docs = part_task(self.parted, "docs")
        docs.claim(claimed_by="worker-docs")
        TaskAttempt.objects.create(task=docs, ended_at=timezone.now(), exit_code=0, result={"recording_source": "hand"})
        docs.complete()
        run_git(self.parted.part_checkout("ui"), "reset", "-q", "--hard", "HEAD~2")
        _commit_in(self.parted.part_checkout("ui"), *EDITS["ui"])
        unreadable = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sibling = Worktree.objects.create(
            ticket=self.parted.ticket, repo_path="sibling", branch="x", extra={"worktree_path": str(unreadable)}
        )
        assert _integrate(self.parted)[0] == 1
        assert stuck_ticket_halt_signals().signals
        newest = self._ticket().newest_task()

        sibling.delete()
        assert Task.objects.replay_orphaned_transitions() == 1

        assert self._ticket().state == Ticket.State.CODED
        assert self._ticket().newest_task() == newest
        assert not stuck_ticket_halt_signals().signals

    def test_a_part_checkout_holding_an_untracked_file_is_left_for_the_reaper_but_still_integrated(self) -> None:
        self._finish("api")
        self._finish("ui")
        self._work("docs")
        (self.parted.part_checkout("docs") / "scratch.txt").write_text("notes\n")
        docs = part_task(self.parted, "docs")
        docs.claim(claimed_by="worker-docs")
        docs.complete()

        assert self._ticket().state == Ticket.State.CODED
        assert (self.parted.part_checkout("docs") / "scratch.txt").exists()
        kept = {record.path for record in list_worktrees(str(self.parted.checkout)) if record.kept}
        assert self.parted.part_checkout("docs").resolve() in kept
        assert run_git(self.parted.checkout, "branch", "--list", self.parted.part_branch("docs"))
        assert not self.parted.part_checkout("api").exists()
        assert all(part.integrated_at is not None for part in TaskPart.objects.filter(ticket=self.parted.ticket))

    def test_a_ticket_whose_parts_are_open_is_never_redispatched_as_a_stuck_ticket(self) -> None:
        self._finish("api")
        self._finish("ui")
        self._work("docs")
        docs = part_task(self.parted, "docs")
        docs.claim(claimed_by="worker-docs")
        TaskAttempt.objects.create(task=docs, ended_at=timezone.now(), exit_code=1, error="result_error: died")
        docs.fail_claimed(reason="the harness died")
        tasks_before = Task.objects.count()

        assert redispatch_stuck_tickets() == 0

        assert Task.objects.count() == tasks_before

    def _ready(self) -> None:
        for name in EDITS:
            self._work(name)
            Task.objects.filter(pk=part_task(self.parted, name).pk).update(status=Task.Status.COMPLETED)

    def test_a_second_integrator_is_refused_without_rolling_back_the_firsts_finished_work(self) -> None:
        self._ready()
        original_merge = integrate._merge
        refusals = []
        second_started = False

        def competing_merge(row, parts, *, before):
            nonlocal second_started
            if not second_started:
                second_started = True
                try:
                    integrate.integrate_parts(self.parted.ticket)
                except TaskPartError as refused:
                    refusals.append(str(refused))
            return original_merge(row, parts, before=before)

        with patch.object(integrate, "_merge", side_effect=competing_merge):
            result = integrate.integrate_parts(self.parted.ticket)

        assert len(refusals) == 1
        assert set(result.names) == set(EDITS)
        for path, text in EDITS.values():
            assert (self.parted.checkout / path).read_text() == text

    def test_a_new_holder_cannot_claim_the_ticket_during_integration(self) -> None:
        self._ready()
        original_merge = integrate._merge

        def competing_claim(row, parts, *, before):
            with pytest.raises(WorktreeOccupiedError):
                acquire(row, holder="another-agent", holder_session="another-run")
            return original_merge(row, parts, before=before)

        with patch.object(integrate, "_merge", side_effect=competing_claim):
            integrate.integrate_parts(self.parted.ticket)

        for path, text in EDITS.values():
            assert (self.parted.checkout / path).read_text() == text

    def test_a_completed_part_still_held_by_a_live_run_is_never_removed(self) -> None:
        self._ready()
        part = TaskPart.objects.get(ticket=self.parted.ticket, name="api")
        acquire(part.worktree, holder="still-running", holder_session="live-run")
        before = self._heads()

        with pytest.raises(TaskPartError, match="held"):
            integrate.integrate_parts(self.parted.ticket)

        assert self._heads() == before
        assert self.parted.part_checkout("api").exists()
        assert not TaskPart.objects.filter(ticket=self.parted.ticket, integrated_at__isnull=False).exists()
