import contextlib
import io
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.models.task_enqueue import (
    DuplicatePhaseTaskError,
    enqueue_phase_task,
    enqueue_phase_task_once,
    enqueue_phase_task_or_skip,
)
from teatree.core.models.task_input_key import finished_same_input, input_key
from tests.factories import planned_ticket, record_test_plan

_GIT = shutil.which("git") or "git"
REASON = "Auto-scheduled testing — run + QA the coding work"


def _git(repo: Path, *args: str) -> None:
    subprocess.run([_GIT, "-C", str(repo), *args], check=True, capture_output=True)


def _commit(repo: Path, name: str, *, push: bool = True) -> None:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", name)
    if push:
        _git(repo, "push", "origin", "HEAD:refs/heads/work")


def _pushed_checkout(case: TestCase) -> Path:
    root = Path(tempfile.mkdtemp())
    case.addCleanup(shutil.rmtree, root, ignore_errors=True)
    subprocess.run([_GIT, "init", "--bare", str(root / "remote.git")], check=True, capture_output=True)
    subprocess.run([_GIT, "init", "-b", "main", str(root / "repo")], check=True, capture_output=True)
    repo = root / "repo"
    _git(repo, "remote", "add", "origin", str(root / "remote.git"))
    _commit(repo, "first")
    _git(repo, "fetch", "origin")
    return repo


def _schedule(ticket: Ticket) -> Task:
    return ticket.schedule_testing()


def _create(ticket: Ticket) -> Task:
    return create_phase_task(ticket, phase="testing", agent_id="testing", reason=REASON)


def _enqueue(ticket: Ticket) -> Task:
    return enqueue_phase_task(ticket=ticket, phase="testing", reason=REASON)


class _MintCase(TestCase):
    def setUp(self) -> None:
        self.repo = _pushed_checkout(self)
        self.ticket = planned_ticket(overlay="test", issue_url="https://example.com/issues/1")
        Worktree.objects.create(ticket=self.ticket, repo_path=str(self.repo), branch="work", extra={})

    def _finished(self, status: str = Task.Status.COMPLETED) -> Task:
        first = self.ticket.schedule_testing()
        Task.objects.filter(pk=first.pk).update(status=status)
        return first


class TestAutomatedEntriesStillGetATaskAfterAFinishedTwin(_MintCase):
    """A finished twin starts nothing, so an automated caller that got it back would leave the ticket waiting."""

    def _runs_again(self, mint: Callable[[Ticket], Task]) -> bool:
        first = self._finished()
        again = mint(self.ticket)
        return again.pk != first.pk and again.status == Task.Status.PENDING and again.input_key == first.input_key

    def test_the_scheduler_mints_the_task_that_advances_the_ticket(self) -> None:
        assert self._runs_again(_schedule)

    def test_the_dispatchers_create_mints(self) -> None:
        assert self._runs_again(_create)

    def test_the_automated_enqueue_mints(self) -> None:
        assert self._runs_again(_enqueue)

    def test_create_returns_the_task_in_flight(self) -> None:
        first = self.ticket.schedule_testing()
        assert _create(self.ticket).pk == first.pk

    def test_enqueue_returns_the_task_in_flight(self) -> None:
        first = self.ticket.schedule_testing()
        assert _enqueue(self.ticket).pk == first.pk


class TestTheSchedulerPreservesTheParent(_MintCase):
    def test_it_refuses_an_unsaved_parent_without_leaving_a_session(self) -> None:
        parent = Task(ticket=self.ticket, phase="coding")
        sessions = self.ticket.sessions.count()

        with pytest.raises(ValueError, match="unsaved related object 'parent_task'"):
            self.ticket.schedule_testing(parent_task=parent)

        assert self.ticket.sessions.count() == sessions
        assert not self.ticket.tasks.exists()


class TestAChangedInputIsNotAFinishedTwin(_MintCase):
    def _twin(self) -> Task | None:
        key = input_key(self.ticket, phase="testing", reason=REASON)
        return finished_same_input(self.ticket, key=key, reason=REASON)

    def test_an_unchanged_input_names_the_finished_task(self) -> None:
        finished = self._finished()

        assert self._twin() == finished

    def test_a_new_commit_is_a_new_input(self) -> None:
        self._finished()
        _commit(self.repo, "second")

        assert self._twin() is None

    def test_an_unpushed_result_is_not_kept(self) -> None:
        _commit(self.repo, "local-only", push=False)
        self._finished()

        assert self._twin() is None

    def test_a_new_plan_is_a_new_input(self) -> None:
        self._finished()
        record_test_plan(self.ticket, plan_text="a later plan")

        assert self._twin() is None

    def test_a_new_held_review_is_a_new_input(self) -> None:
        self._finished()
        review = self.ticket.schedule_review()
        Task.objects.filter(pk=review.pk).update(status=Task.Status.COMPLETED)
        verdict = {"verdict": "hold", "findings": [{"finding": "a blocking defect", "severity": "blocker"}]}
        review.attempts.create(exit_code=0, result={"review_verdict": verdict})

        assert self._twin() is None

    def test_a_failed_task_is_not_a_twin(self) -> None:
        self._finished(Task.Status.FAILED)

        assert self._twin() is None

    def test_an_unreadable_checkout_has_no_twin(self) -> None:
        self._finished()
        Worktree.objects.filter(ticket=self.ticket).update(repo_path="/nonexistent")

        assert self._twin() is None


class TestACheckoutGitCannotRead(_MintCase):
    def test_its_task_is_still_minted(self) -> None:
        not_a_checkout = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, not_a_checkout, ignore_errors=True)
        Worktree.objects.create(ticket=self.ticket, repo_path=str(not_a_checkout), branch="other", extra={})

        assert _create(self.ticket).status == Task.Status.PENDING


class TestTasksCreateOnAnEqualInput(_MintCase):
    def _create(self, reason: str = REASON) -> str:
        err = io.StringIO()
        with contextlib.suppress(SystemExit):
            call_command("tasks", "create", self.ticket.pk, phase="testing", reason=reason, stderr=err)
        return err.getvalue()

    def _completed_by_the_verb(self) -> Task:
        self._create()
        Task.objects.update(status=Task.Status.COMPLETED)
        return Task.objects.get()

    def test_it_refuses_naming_the_finished_task(self) -> None:
        first = self._completed_by_the_verb()

        assert f"TODO-{first.pk} already completed testing from the same input" in self._create()
        assert Task.objects.count() == 1

    def test_the_shared_operator_entry_refuses_the_same_durable_input(self) -> None:
        first = self._completed_by_the_verb()

        with pytest.raises(DuplicatePhaseTaskError, match=f"TODO-{first.pk} already completed testing"):
            enqueue_phase_task_once(ticket=self.ticket, phase="testing", reason=REASON)

        assert Task.objects.count() == 1

    def test_an_automated_once_enqueue_keeps_the_next_phase_runnable(self) -> None:
        first = self._completed_by_the_verb()

        next_task = enqueue_phase_task_or_skip(ticket=self.ticket, phase="testing", reason=REASON)

        assert next_task is not None
        assert next_task.pk != first.pk
        assert next_task.status == Task.Status.PENDING

    def test_a_forced_rerun_creates_and_records_its_reason(self) -> None:
        self._completed_by_the_verb()
        self._create(f"[force-rerun: the first run tested the wrong tenant]\n{REASON}")

        rerun = Task.objects.order_by("pk").last()
        assert rerun.status == Task.Status.PENDING
        assert "[force-rerun: the first run tested the wrong tenant]" in rerun.execution_reason
