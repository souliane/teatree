"""A coding task that completes on a TESTED ticket whose head moved after its testing queues testing again."""

import tempfile
from pathlib import Path

from django.test import TestCase

from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.task_phase_disposition import advance_coded_ticket
from tests._git_repo import make_git_repo, run_git
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import author_ticket


def _coding_task(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    return Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)


def _follow_up(ticket: Ticket, phase: str) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.PENDING)


class TestCodingOnATestedTicket(TestCase):
    def setUp(self) -> None:
        self.tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = make_git_repo(self.tmp_path / "wt")
        self.tested_head = run_git(self.repo, "rev-parse", "HEAD")
        self.ticket = author_ticket(state=Ticket.State.TESTED)
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(self.repo)})

    def _commit(self) -> str:
        run_git(self.repo, "commit", "-q", "--allow-empty", "-m", "sync")
        return run_git(self.repo, "rev-parse", "HEAD")

    def _testing_tasks(self) -> list[Task]:
        return list(Task.objects.filter(ticket=self.ticket, phase="testing"))

    def test_a_moved_head_returns_the_ticket_to_coded_and_queues_testing(self) -> None:
        self.ticket.merge_extra(set_keys={"tested_head": self.tested_head})
        self._commit()
        coding = _coding_task(self.ticket)

        advanced = advance_coded_ticket(coding, self.ticket)

        self.ticket.refresh_from_db()
        [testing] = self._testing_tasks()
        assert advanced is True
        assert self.ticket.state == Ticket.State.CODED
        assert testing.parent_task_id == coding.pk
        assert testing.status == Task.Status.PENDING

    def test_the_head_testing_ran_at_is_a_replay_that_queues_nothing(self) -> None:
        self.ticket.merge_extra(set_keys={"tested_head": self.tested_head})
        coding = _coding_task(self.ticket)

        advanced = advance_coded_ticket(coding, self.ticket)

        self.ticket.refresh_from_db()
        assert advanced is False
        assert self.ticket.state == Ticket.State.TESTED
        assert self._testing_tasks() == []
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith="fsm-wedge:").exists()

    def test_a_ticket_tested_before_heads_were_recorded_is_tested_again_once(self) -> None:
        coding = _coding_task(self.ticket)

        advance_coded_ticket(coding, self.ticket)

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert len(self._testing_tasks()) == 1

    def test_a_replay_after_the_move_queues_no_second_testing_task(self) -> None:
        self.ticket.merge_extra(set_keys={"tested_head": self.tested_head})
        self._commit()
        coding = _coding_task(self.ticket)

        advance_coded_ticket(coding, self.ticket)
        self.ticket.refresh_from_db()
        advance_coded_ticket(coding, self.ticket)

        assert len(self._testing_tasks()) == 1

    def test_testing_records_the_head_it_ran_at_so_the_move_cannot_loop(self) -> None:
        self.ticket.merge_extra(set_keys={"tested_head": self.tested_head})
        live = self._commit()
        coding = _coding_task(self.ticket)
        advance_coded_ticket(coding, self.ticket)
        self.ticket.refresh_from_db()

        self.ticket.test(schedule_followup=False)
        self.ticket.save()
        self.ticket.refresh_from_db()
        advanced = advance_coded_ticket(coding, self.ticket)

        assert self.ticket.extra["tested_head"] == live
        assert advanced is False
        assert self.ticket.state == Ticket.State.TESTED

    def test_an_unreadable_head_proves_nothing_moved(self) -> None:
        ticket = author_ticket(state=Ticket.State.TESTED, issue_url="https://github.com/souliane/teatree/issues/5077")
        coding = _coding_task(ticket)

        advanced = advance_coded_ticket(coding, ticket)

        assert advanced is False
        assert ticket.state == Ticket.State.TESTED

    def test_a_follow_up_already_in_flight_keeps_the_ticket_where_it_is(self) -> None:
        self.ticket.merge_extra(set_keys={"tested_head": self.tested_head})
        self._commit()
        _follow_up(self.ticket, "e2e")
        coding = _coding_task(self.ticket)

        advanced = advance_coded_ticket(coding, self.ticket)

        self.ticket.refresh_from_db()
        assert advanced is False
        assert self.ticket.state == Ticket.State.TESTED
        assert self._testing_tasks() == []
