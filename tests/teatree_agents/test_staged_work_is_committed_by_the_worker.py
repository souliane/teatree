"""A fix a run left staged is committed by the worker and published; no coding or reviewing task is spent on it."""

import datetime as dt
import stat
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agents import attempt_recorder
from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.agents.staged_work import WORKER_COMMIT_KEY
from teatree.core.modelkit.phases import CHECKOUT_PHASES
from teatree.core.models import Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.worktree_occupancy import task_holder_id
from tests._lifecycle_kit import claimed_coding_task, really_pushing
from tests._stranded_fixtures import BRANCH, PUSH_JOB_SUFFIX, Slot, git, push_jobs, run_worker, stand_no_worker_up
from tests.teatree_started_tickets.test_started_tickets import _started, sweep

WORK_DONE = {"summary": "fix: the staged fix", "files_modified": ["fix.txt"], "commands_executed": ["git add fix.txt"]}


class _JudgementFailedError(RuntimeError):
    pass


class _Life:
    slot: Slot


def _staged_fix(tmp_path: Path, number: int, monkeypatch: pytest.MonkeyPatch) -> tuple[Slot, Task]:
    """A coding run whose whole fix sits in the index of its checkout: nothing was committed."""
    stand_no_worker_up(tmp_path, monkeypatch)
    slot = Slot.build(tmp_path)
    git("push", "-q", "origin", BRANCH, cwd=slot.path)
    life = _Life()
    life.slot = slot
    task = claimed_coding_task(life, _started(number, state=Ticket.State.PLAN_RECORDED))
    DBTaskResult.objects.exclude(task_path__endswith=PUSH_JOB_SUFFIX).delete()  # the run is played by the test
    task.refresh_from_db()
    Worktree.objects.filter(ticket=task.ticket).update(
        occupied_by=task_holder_id(task),
        occupied_by_session=task.claimed_by_session,
        occupied_at=timezone.now(),
        occupancy_expires_at=timezone.now() + dt.timedelta(minutes=30),
    )
    (slot.path / "fix.txt").write_text("the fix\n")
    git("add", "fix.txt", cwd=slot.path)
    return slot, task


def _record(task: Task, *, tool_calls: int = 3) -> TaskAttempt:
    return record_result_envelope(task, dict(WORK_DONE), phase="coding", usage=AttemptUsage(tool_calls=tool_calls))


def _staged(slot: Slot) -> str:
    return git("diff", "--cached", "--name-only", cwd=slot.path)


def _phases(ticket: Ticket) -> list[str]:
    return sorted(ticket.tasks.values_list("phase", flat=True))


class TestStagedWorkIsCommittedByTheWorker:
    @pytest.mark.django_db
    def test_the_staged_fix_gets_one_worker_commit_and_push_and_no_second_coding_or_reviewing_task(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1401, monkeypatch)
        before = slot.local_head

        with really_pushing(slot):
            attempt = _record(task)
            sweep()
            assert [job.args_kwargs["args"][0] for job in push_jobs()] == [task.ticket_id]
            run_worker()

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.result[WORKER_COMMIT_KEY] == slot.local_head
        assert git("rev-list", "--count", f"{before}..{BRANCH}", cwd=slot.path) == "1"
        assert git("show", "--name-only", "--format=", BRANCH, cwd=slot.path) == "fix.txt"
        assert slot.origin_head == slot.local_head
        assert task.ticket.tasks.filter(phase="coding").count() == 1
        assert "reviewing" not in _phases(task.ticket)

    @pytest.mark.django_db
    def test_once_the_commit_exists_the_ticket_goes_on_to_its_next_phase(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1402, monkeypatch)

        with really_pushing(slot):
            _record(task)
            sweep()
            assert [job.args_kwargs["args"][0] for job in push_jobs()] == [task.ticket_id]
            run_worker()

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED
        assert _phases(task.ticket) == ["coding", "testing"]

    @pytest.mark.django_db
    def test_control_a_change_the_run_did_not_stage_is_never_committed_for_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1403, monkeypatch)
        (slot.path / "work.txt").write_text("an edit nobody staged\n")
        before = slot.local_head

        _record(task)

        assert slot.local_head == before
        assert _staged(slot) == "fix.txt"

    @pytest.mark.django_db
    def test_a_run_the_gates_refuse_before_the_landing_check_gets_no_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1405, monkeypatch)
        before = slot.local_head

        attempt = _record(task, tool_calls=0)

        assert attempt.error
        assert (slot.local_head, _staged(slot)) == (before, "fix.txt")

    @pytest.mark.django_db
    def test_a_result_refused_after_the_commit_gets_its_change_back_staged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1406, monkeypatch)
        before = slot.local_head

        with patch.object(attempt_recorder, "record_returned_envelopes", return_value="recording refused: later"):
            attempt = _record(task)

        assert attempt.error == "recording refused: later"
        assert (slot.local_head, _staged(slot)) == (before, "fix.txt")
        assert WORKER_COMMIT_KEY not in (attempt.result or {})

    @pytest.mark.django_db
    def test_a_judgement_that_raises_after_the_commit_gets_its_change_back_staged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1410, monkeypatch)
        before = slot.local_head

        def raises(*_args: object, **_kwargs: object) -> object:
            raise _JudgementFailedError

        judgements = [attempt_recorder.pre_record_verdict, raises]

        def second_judgement_raises(*args: object, **kwargs: object) -> object:
            return judgements.pop(0)(*args, **kwargs)

        with (
            patch.object(attempt_recorder, "pre_record_verdict", second_judgement_raises),
            pytest.raises(_JudgementFailedError),
        ):
            _record(task)

        assert (slot.local_head, _staged(slot)) == (before, "fix.txt")

    @pytest.mark.django_db
    def test_a_refused_result_whose_commit_cannot_be_taken_back_names_it_on_the_attempt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1411, monkeypatch)

        def refused_after_a_later_commit(*_args: object, **_kwargs: object) -> str:
            git("commit", "-q", "--allow-empty", "-m", "a later commit", cwd=slot.path)
            return "recording refused: later"

        with patch.object(attempt_recorder, "record_returned_envelopes", refused_after_a_later_commit):
            attempt = _record(task)

        assert attempt.error.startswith("recording refused: later; worker commit left standing: ")
        assert attempt.result[WORKER_COMMIT_KEY][:12] in attempt.error

    @pytest.mark.django_db
    def test_a_checkout_of_the_ticket_the_task_does_not_hold_is_never_committed_in(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1407, monkeypatch)
        Worktree.objects.filter(ticket=task.ticket).update(occupied_by="task:0")
        before = slot.local_head

        attempt = _record(task)

        assert attempt.error.startswith("landing_unverified:")
        assert (slot.local_head, _staged(slot)) == (before, "fix.txt")

    @pytest.mark.django_db
    def test_a_commit_the_run_made_itself_is_not_recorded_as_the_workers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1408, monkeypatch)
        git("commit", "-q", "-m", "fix: committed by the run", cwd=slot.path)

        attempt = _record(task)

        assert attempt.error == ""
        assert WORKER_COMMIT_KEY not in attempt.result

    @pytest.mark.django_db
    def test_control_a_commit_its_hook_refuses_leaves_the_checkout_as_it_was(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1404, monkeypatch)
        hook = slot.path / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        before = slot.local_head

        _record(task)

        task.refresh_from_db()
        assert (slot.local_head, _staged(slot)) == (before, "fix.txt")
        assert task.status != Task.Status.COMPLETED

    @pytest.mark.django_db
    def test_a_round_that_ends_over_an_unpushed_commit_gets_its_next_task_only_once_the_push_landed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slot, task = _staged_fix(tmp_path, 1409, monkeypatch)
        git("commit", "-q", "-m", "fix: committed by the run", cwd=slot.path)

        with really_pushing(slot):
            _record(task)
            before_the_push = _phases(task.ticket)
            sweep()
            run_worker()

        assert {"coding", "debugging"} <= CHECKOUT_PHASES
        assert before_the_push == ["coding"]
        assert slot.origin_head == slot.local_head
        assert _phases(task.ticket) == ["coding", "testing"]
