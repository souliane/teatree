from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion, Session, Task, Ticket, Worktree
from tests._git_forge_fixtures import GitForge
from tests.teatree_core.test_owner_stop_before_first_commit import CARDED_STOP, CLAUDE_ROUTED, UNCARDED_STOP

ARCHITECTURE_STOP = dict(CARDED_STOP, user_input_kind=AdminDecision.ARCHITECTURE.value)


class TestACleanOwnerStopIsAskedNotRefused(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def claimed_coding_task(self, *, dirty: bool = False) -> Task:
        ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        forge = GitForge(self._tmp_path / f"repo-{ticket.pk}")
        forge.commit({"README.md": "seed\n"})
        forge.checkout(f"feature-{ticket.pk}", new=True)
        if dirty:
            (forge.root / "README.md").write_text("edited\n", encoding="utf-8")
        Worktree.objects.create(
            ticket=ticket, repo_path="org/repo", branch=f"feature-{ticket.pk}", extra={"worktree_path": str(forge.root)}
        )
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
        )
        task.claim(claimed_by="loop-slot")
        return task

    def test_a_carded_stop_on_clean_worktrees_records_the_owner_question(self) -> None:
        task = self.claimed_coding_task()

        attempt = record_result_envelope(task, ARCHITECTURE_STOP, phase="coding", usage=CLAUDE_ROUTED)

        task.refresh_from_db()
        assert (attempt.outcome, task.status) == ("success", Task.Status.COMPLETED), attempt.error
        assert DeferredQuestion.objects.filter(parked_task=task).count() == 1

    def test_a_carded_stop_with_uncommitted_tracked_changes_is_still_refused(self) -> None:
        task = self.claimed_coding_task(dirty=True)

        attempt = record_result_envelope(task, ARCHITECTURE_STOP, phase="coding", usage=CLAUDE_ROUTED)

        assert attempt.error.startswith("landing_unverified:")
        assert not DeferredQuestion.objects.filter(parked_task=task).exists()

    def test_a_stop_without_a_card_is_still_refused(self) -> None:
        task = self.claimed_coding_task()

        attempt = record_result_envelope(task, dict(UNCARDED_STOP), phase="coding", usage=CLAUDE_ROUTED)

        assert attempt.error.startswith("landing_unverified:")
