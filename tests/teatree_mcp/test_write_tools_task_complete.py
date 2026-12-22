import tempfile
from pathlib import Path

from asgiref.sync import async_to_sync
from django.test import TestCase

from teatree.core.modelkit.task_failure_taxonomy import GIT_READS_UNSETTLED_PREFIX, RecoveryStrategy, recovery_strategy
from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.mcp.write_tools import _task_complete
from tests._merge_chain_fixtures import planned_ticket
from tests.teatree_core.models._shared import _advance_work_started_to_plan_recorded
from tests.teatree_core.models.test_task_attempt_settlement import PASSED_TESTS


class TestTheCompletionToolOnACheckoutGitCannotRead(TestCase):
    def test_a_coding_result_is_kept_on_a_failed_attempt_for_the_retry(self) -> None:
        ticket = Ticket.objects.create()
        ticket.scope()
        ticket.save()
        ticket.start()
        ticket.save()
        _advance_work_started_to_plan_recorded(ticket)
        not_a_checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        Worktree.objects.create(
            ticket=ticket, repo_path="backend", branch="work", extra={"worktree_path": str(not_a_checkout)}
        )
        task = ticket.tasks.get(phase="coding", status=Task.Status.PENDING)
        task.claim(claimed_by="worker")

        answer = async_to_sync(_task_complete)(task.pk)

        task.refresh_from_db()
        ticket.refresh_from_db()
        assert answer["ok"] is False
        assert task.attempts.get().error.startswith(GIT_READS_UNSETTLED_PREFIX)
        assert task.status == Task.Status.FAILED
        assert recovery_strategy(task.failure_kind) is RecoveryStrategy.RETRY
        assert ticket.state == Ticket.State.PLAN_RECORDED

    def test_records_the_refusal_and_leaves_the_task_to_its_retry(self) -> None:
        ticket = planned_ticket(Ticket.State.CODED)
        not_a_checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        Worktree.objects.create(
            ticket=ticket, repo_path="backend", branch="work", extra={"worktree_path": str(not_a_checkout)}
        )
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="testing"), phase="testing"
        )
        task.claim(claimed_by="worker")
        TaskAttempt.objects.create(task=task, exit_code=0, result=PASSED_TESTS)

        answer = async_to_sync(_task_complete)(task.pk)

        task.refresh_from_db()
        ticket.refresh_from_db()
        assert answer["ok"] is False
        assert task.attempts.latest("pk").error.startswith(GIT_READS_UNSETTLED_PREFIX)
        assert task.status == Task.Status.FAILED
        assert recovery_strategy(task.failure_kind) is RecoveryStrategy.RETRY
        assert ticket.state == Ticket.State.CODED
