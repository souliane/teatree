import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import DIRTY_CHECKOUT_PREFIX, record_result_envelope
from teatree.core.modelkit.task_failure_taxonomy import FailureKind, RecoveryStrategy, recovery_strategy
from teatree.core.models import Session, Task, Ticket, Worktree, git_outside_the_lock, ticket_e2e_route
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests.factories import planned_ticket

_GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
_TESTED = {
    "summary": "the unit tests pass",
    "tests_run": [{"name": "unit", "command": "uv run pytest", "passed": True}],
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=os.environ | _GIT_ENV, capture_output=True)


class TestTheResultIsSavedWithNoGitInsideTheWriteLock(TestCase):
    @pytest.fixture(autouse=True)
    def _checkouts(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"FACTORY_WRITE_GUARD": "raise"}))
        ticket = planned_ticket(overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        self.task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="testing"), phase="testing"
        )
        self.task.claim(claimed_by="loop-slot")
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "--initial-branch=main")
        (self.repo / "README.md").write_text("seed\n")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "seed")
        _git(self.repo, "checkout", "-b", "feature")
        (self.repo / "f0.txt").write_text("0\n")
        _git(self.repo, "add", "f0.txt")
        _git(self.repo, "commit", "-m", "add f0")
        Worktree.objects.create(
            ticket=ticket, repo_path=str(self.repo), branch="feature", extra={"worktree_path": str(self.repo)}
        )

    def test_a_passing_testing_result_completes_and_advances_the_ticket(self) -> None:
        attempt = record_result_envelope(self.task, _TESTED, phase="testing")

        self.task.refresh_from_db()
        assert attempt.error == ""
        assert self.task.status == Task.Status.COMPLETED
        assert Ticket.objects.get(pk=self.task.ticket_id).state == Ticket.State.TESTED

    def test_a_dirty_checkout_still_fails_the_attempt_for_a_corrective_retry(self) -> None:
        (self.repo / "README.md").write_text("work not yet committed\n")

        attempt = record_result_envelope(self.task, _TESTED, phase="testing")

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert attempt.error.startswith(DIRTY_CHECKOUT_PREFIX)
        assert Ticket.objects.get(pk=self.task.ticket_id).state == Ticket.State.CODED

    def test_past_the_round_cap_no_git_runs_inside_the_lock_and_the_attempt_fails_to_be_retried(self) -> None:
        with (
            patch.dict(ticket_e2e_route._TRANSITION_READS, clear=True),
            patch.object(git_outside_the_lock, "GIT_REPLAY_ROUNDS", 1),
        ):
            attempt = record_result_envelope(self.task, _TESTED, phase="testing")

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert self.task.failure_kind == FailureKind.DATABASE_LOCKED
        assert recovery_strategy(self.task.failure_kind) is RecoveryStrategy.RETRY
        assert "none ran inside a transaction" in attempt.error
        assert Ticket.objects.get(pk=self.task.ticket_id).state == Ticket.State.CODED
