"""A launcher that finds no idle sandbox slot waits a growing while, then fails the task naming that cause."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar

import pytest
from claude_agent_sdk import ProcessError
from django.test import TransactionTestCase
from django.utils import timezone

from teatree.agent_sandbox.job_placement import lost_because
from teatree.agent_sandbox.placement import NoIdleSlotError, SlotLostMidRunError
from teatree.core.modelkit.task_failure_taxonomy import NO_SANDBOX_SLOT_TEXT, FailureKind
from teatree.core.models import Task, TaskAttempt
from teatree.core.sandbox_slot_wait import NO_SLOT_WAITS_SECONDS
from teatree.core.tasks import execute_task
from tests._fake_claude_cli_kit import harness_spawning, installed_fake_claude_cli
from tests._routed_dispatch_kit import PHASE, admit_dispatch_loop, install_skill_root, new_planned_task, use_config_db
from tests.teatree_core.test_crashed_cli_error_output import cli_source

EX_TEMPFAIL = 75


def test_the_sandbox_clients_message_carries_the_text_the_taxonomy_matches() -> None:
    assert NO_SANDBOX_SLOT_TEXT in str(NoIdleSlotError.under(Path("/run/factory-agent-run-sockets"), waited=30.0))


# TransactionTestCase: execute_task samples usage on a worker thread that a TestCase transaction locks out
class TestALauncherThatLosesTheSeatRace(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}

    def setUp(self) -> None:
        use_config_db(self, {})
        install_skill_root(self)
        admit_dispatch_loop()
        self.task = new_planned_task()

    def dispatch(self, **script: Sequence[str] | Mapping[str, str | int]) -> object:
        directory = Path(self.enterContext(TemporaryDirectory()))
        cli = self.enterContext(installed_fake_claude_cli(directory, cli_source(**script)))
        self.enterContext(harness_spawning(cli))
        return execute_task.func(self.task.pk, PHASE)

    def no_slot(self) -> object:
        return self.dispatch(
            stderr_lines=["no idle sandbox slot under /run/factory-agent-run-sockets"],
            die={"exit_code": EX_TEMPFAIL},
            dies_during="handshake",
        )

    def wait_it_out(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(not_before=None)

    def test_the_task_waits_pending_with_its_seat_released_and_is_named_a_slot_wait(self) -> None:
        result = self.no_slot()

        task = Task.objects.get(pk=self.task.pk)
        assert task.status == Task.Status.PENDING
        assert not task.claimed_by
        assert not task.failure_kind
        (attempt,) = TaskAttempt.objects.filter(task=task)
        assert attempt.failure_kind == FailureKind.NO_SANDBOX_SLOT
        assert FailureKind.NO_SANDBOX_SLOT.label == "Waiting for a sandbox slot"
        assert isinstance(result, dict)
        assert "skipped" in result

    def test_confirmed_pod_memory_loss_is_kept_on_the_pending_attempt(self) -> None:
        reason = lost_because({"status": {"containerStatuses": [{"state": {"terminated": {"reason": "OOMKilled"}}}]}})
        loss = SlotLostMidRunError.under(Path("/run/agent"), because=f"the run's pod was {reason}")
        self.dispatch(stderr_lines=[str(loss)], die={"exit_code": EX_TEMPFAIL}, dies_during="handshake")
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert "OOMKilled" in self.task.attempts.latest("pk").error

    def test_each_try_that_finds_no_slot_waits_longer_than_the_last(self) -> None:
        waits = []
        for _ in NO_SLOT_WAITS_SECONDS:
            self.no_slot()
            parked_until = Task.objects.get(pk=self.task.pk).not_before
            assert parked_until is not None
            waits.append(round((parked_until - timezone.now()).total_seconds(), -1))
            self.wait_it_out()

        assert waits == [round(seconds, -1) for seconds in NO_SLOT_WAITS_SECONDS]

    def test_after_the_last_wait_the_task_fails_naming_the_cause(self) -> None:
        for _ in NO_SLOT_WAITS_SECONDS:
            self.no_slot()
            self.wait_it_out()

        self.no_slot()

        task = Task.objects.get(pk=self.task.pk)
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.NO_SANDBOX_SLOT
        assert "no idle sandbox slot" in task.failure_reason
        assert f"gave up after {len(NO_SLOT_WAITS_SECONDS)} waits" in task.failure_reason

    def test_any_other_exit_is_still_a_crash(self) -> None:
        with pytest.raises(ProcessError):
            self.dispatch(die={"exit_code": 3}, dies_during="handshake")

        assert Task.objects.get(pk=self.task.pk).status == Task.Status.FAILED
