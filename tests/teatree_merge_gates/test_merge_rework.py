from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.models import DeferredQuestion, Task, Ticket
from teatree.merge_gates.merge_rework import REWORK_MARKER, schedule_merge_rework
from tests._merge_chain_fixtures import planned_ticket

_MR = "https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/99"
_HEAD = "b" * 40
_LINES = ["test_value: tests/test_a.py::test_x is REDUNDANT, pinned by tests/test_a.py::test_y", "cleanliness: x.py:12"]


class TestAFixRoundIsOneCodingTaskCarryingTheWholeList(TestCase):
    def test_it_is_scheduled_on_a_review_requested_ticket_with_every_line(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)

        rework = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)

        assert rework.task is not None
        assert rework.task.phase == "coding"
        assert rework.task.status == Task.Status.PENDING
        for text in (_MR, _HEAD, *_LINES):
            assert text in rework.task.execution_reason

    def test_it_is_scheduled_on_an_ignoredplanned_ticket(self) -> None:
        ticket = planned_ticket(Ticket.State.IGNORED)

        rework = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)

        assert rework.task is not None
        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.IGNORED

    def test_the_same_head_is_never_scheduled_twice(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)

        first = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)
        again = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)

        assert first.task is not None
        assert again.task is None
        assert again.detail == ""
        assert Task.objects.filter(ticket=ticket, phase="coding").count() == 1

    def test_a_new_head_gets_its_own_round_once_the_last_coder_is_done(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        first = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)
        assert first.task is not None
        Task.objects.filter(pk=first.task.pk).update(status=Task.Status.COMPLETED)

        second = schedule_merge_rework(ticket, url=_MR, head="d" * 40, lines=["cleanliness: y.py:3"])

        assert second.task is not None
        assert second.task.pk != first.task.pk
        assert REWORK_MARKER + " " + "d" * 40 in second.task.execution_reason

    def test_a_coder_already_running_is_named_and_no_second_one_is_started(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        running = schedule_merge_rework(ticket, url=_MR, head="d" * 40, lines=["cleanliness: y.py:3"])
        assert running.task is not None

        rework = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)

        assert rework.task is None
        assert f"coding task {running.task.pk} is already running" in rework.detail
        assert Task.objects.filter(ticket=ticket, phase="coding").count() == 1

    def test_a_failed_round_on_an_ignored_ticket_is_reported_as_not_retried(self) -> None:
        ticket = planned_ticket(Ticket.State.IGNORED)
        failed = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES).task
        assert failed is not None
        Task.objects.filter(pk=failed.pk).update(status=Task.Status.FAILED, failure_reason="harness_crash: boom\nmore")

        again = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)

        assert again.task is None
        assert f"coding task {failed.pk} failed (harness_crash: boom)" in again.detail
        assert "is not retried" in again.detail

    def test_a_failed_round_on_a_live_ticket_is_left_to_the_recovery_sweep(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        failed = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES).task
        assert failed is not None
        Task.objects.filter(pk=failed.pk).update(status=Task.Status.FAILED, failure_reason="harness_crash: boom")

        again = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)

        assert "the recovery sweep retries it" in again.detail

    def test_a_ticket_with_no_plan_says_why_it_cannot_be_scheduled(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED, planned=False)

        rework = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)

        assert rework.task is None
        assert rework.detail.startswith("fix round: cannot schedule")
        assert not Task.objects.filter(ticket=ticket).exists()


class TestACompletedFixRoundDoesNotMoveOrWedgeTheTicket(TestCase):
    def _complete(self, state: str) -> Ticket:
        ticket = planned_ticket(state)
        rework = schedule_merge_rework(ticket, url=_MR, head=_HEAD, lines=_LINES)
        assert rework.task is not None
        rework.task.claim(claimed_by="loop-slot")

        attempt = record_result_envelope(
            rework.task, {"summary": "dropped the tests", "files_modified": [{"path": "t.py", "action": "modified"}]}
        )

        assert attempt.error == ""
        assert Task.objects.get(pk=rework.task.pk).status == Task.Status.COMPLETED
        return Ticket.objects.get(pk=ticket.pk)

    def test_a_review_requested_ticket_stays_where_it_is(self) -> None:
        ticket = self._complete(Ticket.State.REVIEW_REQUESTED)

        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert Task.objects.filter(ticket=ticket).count() == 1
        assert not DeferredQuestion.objects.exists()

    def test_an_ignored_ticket_stays_ignored(self) -> None:
        ticket = self._complete(Ticket.State.IGNORED)

        assert ticket.state == Ticket.State.IGNORED
        assert Task.objects.filter(ticket=ticket).count() == 1
        assert not DeferredQuestion.objects.exists()
