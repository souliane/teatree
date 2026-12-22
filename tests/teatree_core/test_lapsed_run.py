from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core import agent_runner as agent_runner_mod
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.errors import LeaseLostError
from teatree.core.tasks import execute_task

_CODING_ENVELOPE = {"summary": "fixed", "files_modified": [{"path": "a.py", "action": "modified"}]}
_CANCEL_REASON = "superseded by a newer plan"
_OWN_RECORD = {"error": "the run crashed", "result": {"note": "kept"}, "artifact_path": "out/run.log"}


def _pending_coding_task() -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree")
    session = Session.objects.create(ticket=ticket, overlay="t3-teatree")
    return Task.objects.create(ticket=ticket, session=session, phase="coding")


def _operator_cancels(claimed: Task) -> None:
    call_command("tasks", "cancel", claimed.pk, confirm=True, reason=_CANCEL_REASON, stop=True)
    holder_still_named = Task.objects.get(pk=claimed.pk).claimed_by == "task-worker"
    assert holder_still_named, (
        "a cancel under a live holder keeps the claim fields; without them the guard is not tested"
    )


def _attempt_kinds(task: Task) -> list[str]:
    return list(TaskAttempt.objects.filter(task=task).order_by("pk").values_list("failure_kind", flat=True))


def _last_attempt(task: Task) -> TaskAttempt:
    return TaskAttempt.objects.filter(task=task).latest("pk")


class TestARunThatEndsAfterItsRowWasCancelled(TestCase):
    def setUp(self) -> None:
        self.task = _pending_coding_task()

    def test_its_late_attempt_is_a_cancel_and_the_cancel_stands(self) -> None:
        def fake_runner(claimed: Task, **_: object) -> object:
            _operator_cancels(claimed)
            return record_result_envelope(claimed, _CODING_ENVELOPE)

        with (
            patch.object(agent_runner_mod, "get_agent_runner", return_value=fake_runner),
            pytest.raises(LeaseLostError),
        ):
            execute_task.func(self.task.pk, self.task.phase)

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert self.task.failure_kind == FailureKind.CANCELLED
        assert self.task.failure_reason == f"cancelled: {_CANCEL_REASON}"
        assert _attempt_kinds(self.task) == [FailureKind.CANCELLED, FailureKind.CANCELLED]
        assert _CANCEL_REASON in _last_attempt(self.task).error
        assert _last_attempt(self.task).usage_unknown is True


class TestTheInterruptionKeepsTheRunsOwnRecord(TestCase):
    def setUp(self) -> None:
        self.task = _pending_coding_task()
        self.claimed = Task.objects.get(pk=self.task.pk)
        self.claimed.claim(claimed_by="task-worker")
        _operator_cancels(self.claimed)

    def test_a_cancelled_row_keeps_the_result_artifact_and_error_beside_the_cancel(self) -> None:
        self.claimed.complete_with_attempt(exit_code=1, **_OWN_RECORD)

        attempt = _last_attempt(self.task)
        assert attempt.failure_kind == FailureKind.CANCELLED
        assert attempt.error.startswith(f"cancelled: {_CANCEL_REASON} (run interrupted: ")
        assert _OWN_RECORD["error"] not in attempt.error
        assert attempt.result["note"] == "kept"
        assert attempt.result["run_error"] == _OWN_RECORD["error"]
        assert attempt.artifact_path == _OWN_RECORD["artifact_path"]

    def test_a_run_with_no_error_text_adds_no_run_error(self) -> None:
        self.claimed.complete_with_attempt(exit_code=1)

        attempt = _last_attempt(self.task)
        assert attempt.failure_kind == FailureKind.CANCELLED
        assert "run_error" not in attempt.result
