"""The need check records the default-branch commit it saw and runs again at claim once the branch has moved."""

import json
import tempfile
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import patch

from django.db.models.signals import post_save
from django.test import TestCase, override_settings

from teatree.core.intake.need_check_head import SEEN_HEADS_KEY, recheck_need_at_claim
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.models.ticket_wanted_record import stored_verdict
from teatree.core.signals import _auto_enqueue_task
from teatree.core.tasks import execute_provision, execute_task
from tests._git_repo import make_git_repo, run_git
from tests.teatree_core.test_tasks import IMMEDIATE_BACKEND


def _started(number: int) -> Ticket:
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        issue_url=f"https://gitlab.com/acme/app/-/issues/{number}",
        repos=["repo-a"],
        extra={"branch": f"ac-repo-a-{number}-x"},
    )
    ticket.state = Ticket.State.WORK_STARTED
    ticket.save(update_fields=["state"])
    return ticket


def _default_branch_moves(checkout: Path) -> str:
    run_git(checkout, "commit", "-q", "--allow-empty", "-m", "someone else landed")
    run_git(checkout, "update-ref", "refs/remotes/origin/main", "HEAD")
    return run_git(checkout, "rev-parse", "HEAD")


@override_settings(**IMMEDIATE_BACKEND)
class TestTheNeedCheckFollowsTheDefaultBranch(TestCase):
    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.checkout = make_git_repo(Path(scratch.name) / "repo-a")
        run_git(self.checkout, "update-ref", "refs/remotes/origin/main", "HEAD")
        run_git(self.checkout, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.other = _started(1)
        self.ticket = _started(2)
        Worktree.objects.create(
            ticket=self.ticket, repo_path="repo-a", branch="main", extra={"worktree_path": str(self.checkout)}
        )

    def _judging(self, answer: dict[str, object]) -> AbstractContextManager[object]:
        return patch("teatree.agents.one_shot.run_one_shot_strict", return_value=json.dumps(answer))

    def _planning_task_after_provisioning(self) -> Task:
        from teatree.core.runners.base import RunnerResult

        with (
            patch("teatree.core.runners.WorktreeProvisioner") as provisioner,
            patch("teatree.core.intake.landscape_persist.run_landscape", return_value={}),
            self._judging({"verdict": "WORK"}),
        ):
            provisioner.return_value.run.return_value = RunnerResult(ok=True, detail="provisioned 1 worktree(s)")
            execute_provision.enqueue(self.ticket.pk)
        return self.ticket.tasks.get(phase="planning")

    def test_the_check_records_the_default_branch_commit_it_saw(self) -> None:
        seen = run_git(self.checkout, "rev-parse", "refs/remotes/origin/main")

        self._planning_task_after_provisioning()

        self.ticket.refresh_from_db()
        assert self.ticket.extra[SEEN_HEADS_KEY] == {"repo-a": seen}

    def test_a_claim_after_the_branch_moved_reruns_the_check_and_stops_work_no_longer_needed(self) -> None:
        task = self._planning_task_after_provisioning()
        moved_to = _default_branch_moves(self.checkout)
        waits = {"verdict": "WAIT_FOR", "target": str(self.other.pk), "reason": "both rewrite repo-a/a.py"}

        with self._judging(waits), patch("teatree.core.agent_runner.get_agent_runner") as runner:
            result = execute_task.func(task.pk, task.phase)

        task.refresh_from_db()
        self.ticket.refresh_from_db()
        runner.assert_not_called()
        assert "WAIT_FOR" in result["skipped"]
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.SUPERSEDED
        assert stored_verdict(self.ticket).verdict == "WAIT_FOR"
        assert self.ticket.extra[SEEN_HEADS_KEY] == {"repo-a": moved_to}

    def test_control_an_unmoved_branch_asks_nothing_again(self) -> None:
        task = self._planning_task_after_provisioning()

        with patch("teatree.agents.one_shot.run_one_shot_strict", side_effect=AssertionError("asked again")):
            reran = recheck_need_at_claim(task)

        assert reran is False
        assert stored_verdict(Ticket.objects.get(pk=self.ticket.pk)).verdict == "WORK"
