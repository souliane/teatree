"""A rolled-back part completion leaves Git and its source checkouts available for retry."""

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import TransactionTestCase

from teatree.core.models import Task, TaskPart, Ticket
from teatree.core.task_parts.errors import TaskPartError
from teatree.core.task_parts.integrate import integrate_parts
from tests._git_repo import git_identity_env, run_git
from tests.teatree_core.task_parts._parts_kit import build_ticket, part_task, split
from tests.teatree_core.task_parts.test_advance import EDITS, THREE


def _complete_then_roll_back(task: Task) -> None:
    with transaction.atomic():
        task.complete()
        msg = "rollback witness"
        raise RuntimeError(msg)


class TestPartCompletionCommit(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, git_identity_env()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parted = build_ticket(Path(temporary.name))
        out, error = split(self.parted, *THREE)
        assert len(json.loads(out)["parts"]) == 3, (out, error)

    def _ready_part(self, name: str) -> Task:
        relative, text = EDITS[name]
        path = self.parted.part_checkout(name)
        (path / relative).write_text(text)
        run_git(path, "add", "-A")
        run_git(path, "commit", "-q", "-m", f"edit {relative}")
        task = part_task(self.parted, name)
        task.claim(claimed_by=f"worker-{name}")
        return task

    def test_staging_in_a_sibling_part_leaves_this_parts_completion_alone(self) -> None:
        task = self._ready_part("api")
        sibling = self.parted.part_checkout("ui")
        with self.parted.ticket.read_git_before_completing("coding"):
            relative, text = EDITS["ui"]
            (sibling / relative).write_text(text)
            run_git(sibling, "add", relative)
            task.complete_with_attempt()
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert TaskPart.objects.open_for(self.parted.ticket).count() == 3

    def test_a_rolled_back_last_completion_preserves_git_and_checkouts_and_retry_integrates_once(self) -> None:
        for name in ("api", "ui"):
            self._ready_part(name).complete()
        last = self._ready_part("docs")

        with pytest.raises(RuntimeError, match="rollback witness"):
            _complete_then_roll_back(last)

        assert run_git(self.parted.checkout, "rev-parse", "HEAD") == self.parted.base_sha
        assert all(self.parted.part_checkout(name).is_dir() for name in EDITS)
        assert TaskPart.objects.open_for(self.parted.ticket).count() == 3
        last.refresh_from_db()
        assert last.status == Task.Status.CLAIMED

        last.complete()

        self.parted.ticket.refresh_from_db()
        assert self.parted.ticket.state == Ticket.State.CODED
        assert not TaskPart.objects.open_for(self.parted.ticket).exists()
        assert all((self.parted.checkout / relative).read_text() == text for relative, text in EDITS.values())
        head = run_git(self.parted.checkout, "rev-parse", "HEAD")
        last._apply_phase_transition()
        assert run_git(self.parted.checkout, "rev-parse", "HEAD") == head

    def test_manual_integration_refuses_a_surrounding_transaction_without_touching_git(self) -> None:
        for name in EDITS:
            self._ready_part(name)
        Task.objects.filter(ticket=self.parted.ticket).update(status=Task.Status.COMPLETED)

        with pytest.raises(TaskPartError, match="transaction"), transaction.atomic():
            integrate_parts(self.parted.ticket)

        assert run_git(self.parted.checkout, "rev-parse", "HEAD") == self.parted.base_sha
        assert all(self.parted.part_checkout(name).is_dir() for name in EDITS)
        assert TaskPart.objects.open_for(self.parted.ticket).count() == 3
