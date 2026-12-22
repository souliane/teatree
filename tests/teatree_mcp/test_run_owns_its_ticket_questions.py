"""A run answers the questions raised on its own ticket and no other run's."""

from django.test import TestCase

from teatree.core.models import DeferredQuestion, Task, Ticket
from teatree.mcp.access import NOT_ON_THIS_RUN, Caller, CallerKind, Subject, SubjectKind, ownership_refusal
from teatree.mcp.run_scope import RunOwn, ticket_references
from teatree.types import AskerLevel
from tests.factories import TaskFactory, TicketFactory


def _question_on(ticket: Ticket) -> DeferredQuestion:
    task: Task = TaskFactory(ticket=ticket, status=Task.Status.COMPLETED)
    return DeferredQuestion.objects.create(question="which way?", audience="internal", parked_task=task)


def _run_on(ticket: Ticket) -> Caller:
    own = RunOwn(TaskFactory(ticket=ticket).pk, ticket.pk, frozenset(ticket_references(ticket)))
    return Caller("run", AskerLevel.UNKNOWN, CallerKind.RUN, "test", own=own)


class TestARunAnswersItsOwnTicketsQuestionsOnly(TestCase):
    def test_a_question_on_the_runs_own_ticket_is_its_own(self) -> None:
        ticket = TicketFactory()

        refusal = ownership_refusal(_run_on(ticket), Subject(SubjectKind.QUESTION, str(_question_on(ticket).pk)))

        assert refusal == ""

    def test_a_question_on_another_ticket_is_not_on_this_run(self) -> None:
        other = _question_on(TicketFactory())

        refusal = ownership_refusal(_run_on(TicketFactory()), Subject(SubjectKind.QUESTION, str(other.pk)))

        assert refusal == NOT_ON_THIS_RUN

    def test_a_question_that_names_no_ticket_or_does_not_exist_is_not_on_this_run(self) -> None:
        run = _run_on(TicketFactory())
        unattached = DeferredQuestion.objects.create(question="which way?", audience="internal")

        for ref in (str(unattached.pk), "0"):
            assert ownership_refusal(run, Subject(SubjectKind.QUESTION, ref)) == NOT_ON_THIS_RUN
