"""A part stopped for the owner resumes in its own checkout; the ticket moves on once every part is merged."""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TransactionTestCase

from teatree.core.models import DeferredQuestion, Session, Task, TaskAttempt, TaskPart, Ticket
from teatree.core.models.task_checkout import task_checkout_path
from teatree.core.models.task_handoff import schedule_card_discussion, schedule_resume
from tests._git_repo import git_identity_env, run_git
from tests._owner_channel import answer_on_slack, owner_stop
from tests.teatree_core.task_parts._parts_kit import PartedTicket, build_ticket, part_task, split

THREE = ("api=src/api/**", "ui=src/ui/**", "docs=docs/**")
EDITS = {
    "api": ("src/api/handler.py", "def handle():\n    return 'api v2'\n"),
    "ui": ("src/ui/page.py", "def render():\n    return 'ui v2'\n"),
    "docs": ("docs/guide.md", "# guide v2\n"),
}


class ResumedPartTests(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, git_identity_env()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parted: PartedTicket = build_ticket(Path(temporary.name))
        split(self.parted, *THREE)

    def _work(self, name: str) -> None:
        path, text = EDITS[name]
        checkout = self.parted.part_checkout(name)
        (checkout / path).write_text(text)
        run_git(checkout, "add", "-A")
        run_git(checkout, "commit", "-q", "-m", f"edit {path}")

    def _finish(self, task: Task, name: str) -> None:
        self._work(name)
        task.claim(claimed_by=f"worker-{name}")
        task.complete()

    def _stop_for_the_owner(self, name: str) -> Task:
        task = part_task(self.parted, name)
        task.claim(claimed_by=f"worker-{name}")
        TaskAttempt.objects.create(task=task, result=owner_stop("v1 or v2 of the handler?", "product_scope"))
        task.complete()
        return task

    def _ticket(self) -> Ticket:
        ticket = self.parted.ticket
        ticket.refresh_from_db()
        return ticket

    def _open_parts(self) -> int:
        return TaskPart.objects.open_for(self.parted.ticket).count()

    def test_a_part_resumed_on_the_owners_answer_runs_in_its_own_checkout(self) -> None:
        child = schedule_resume(self._stop_for_the_owner("api"), answer="use the v2 handler", question="v1 or v2?")

        assert task_checkout_path(child) == str(self.parted.part_checkout("api"))
        assert part_task(self.parted, "api").pk == child.pk

    def test_a_part_resumed_for_a_card_discussion_runs_in_its_own_checkout(self) -> None:
        child = schedule_card_discussion(self._stop_for_the_owner("api"), event_id="E1", message="why v2?")

        assert task_checkout_path(child) == str(self.parted.part_checkout("api"))
        assert part_task(self.parted, "api").pk == child.pk

    def test_an_existing_followup_cannot_consume_the_answer_to_a_parked_part(self) -> None:
        parked = self._stop_for_the_owner("api")
        followup = Task.objects.create(
            ticket=parked.ticket,
            session=Session.objects.create(ticket=parked.ticket),
            phase=parked.phase,
            parent_task=parked,
            execution_reason="Check the other edits",
        )
        question = DeferredQuestion.objects.get(parked_task=parked)
        answer = "use the v2 handler"

        answer_on_slack(question, answer)

        resumed = part_task(self.parted, "api")
        assert resumed.parent_task_id == parked.pk
        assert answer in resumed.execution_reason
        assert task_checkout_path(resumed) == str(self.parted.part_checkout("api"))
        assert schedule_resume(parked, answer=answer, question=question.question).pk == resumed.pk
        assert parked.child_tasks.count() == 2
        followup.refresh_from_db()
        assert followup.execution_reason == "Check the other edits"

    def test_the_other_parts_finishing_never_merge_a_part_still_waiting_for_the_owner(self) -> None:
        parked = self._stop_for_the_owner("api")
        self._finish(part_task(self.parted, "ui"), "ui")
        self._finish(part_task(self.parted, "docs"), "docs")

        assert self._ticket().state == Ticket.State.PLAN_RECORDED
        assert self._open_parts() == 3
        assert self.parted.part_checkout("api").is_dir()

        self._finish(schedule_resume(parked, answer="use the v2 handler"), "api")

        assert self._ticket().state == Ticket.State.CODED
        for path, text in EDITS.values():
            assert (self.parted.checkout / path).read_text() == text

    def test_a_coding_task_that_is_no_parts_never_moves_a_ticket_with_open_parts_on(self) -> None:
        stray = Task.objects.create(
            ticket=self.parted.ticket, session=part_task(self.parted, "api").session, phase="coding"
        )

        stray.claim(claimed_by="worker-stray")
        stray.complete()

        assert self._ticket().state == Ticket.State.PLAN_RECORDED
        assert self._open_parts() == 3
