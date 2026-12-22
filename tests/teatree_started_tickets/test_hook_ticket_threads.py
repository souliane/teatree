"""An owner question posts into its ticket's thread, and a run names its ticket in the env of its agent process."""

import pytest

from teatree.core.models import DeferredQuestion, Session, Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.core.owner_dm.question_ticket import single_question_ticket_id
from teatree.started_tickets.asks import AskKind, record_ask
from teatree.started_tickets.ticket_identity import ROOM_ENV
from tests._merge_chain_fixtures import planned_ticket
from tests._session_guard_fixtures import Call, ToolCallHarness, drive, guarded_task


@pytest.fixture
def overlay():
    return get_overlay("t3-teatree")


def _ask_of(ticket: Ticket) -> DeferredQuestion:
    return record_ask(ticket, AskKind.CANCEL, anchor_pk=1, problem="paused")


@pytest.mark.django_db
class TestAnAskPostsIntoItsTicketsThread:
    def test_the_ticket_the_ask_names_is_the_ticket_of_the_question(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)

        assert single_question_ticket_id(_ask_of(ticket)) == ticket.pk

    def test_an_ask_whose_ticket_is_gone_names_no_ticket_and_core_is_not_asked_instead(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        question = _ask_of(ticket)
        other = planned_ticket(Ticket.State.WORK_STARTED)
        DeferredQuestion.objects.filter(pk=question.pk).update(task_session_id=Session.objects.create(ticket=other).pk)
        question.refresh_from_db()
        Ticket.objects.filter(pk=ticket.pk).delete()

        assert single_question_ticket_id(question) is None

    def test_without_the_hook_core_resolves_the_question_from_its_own_source(
        self, overlay, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        question = _ask_of(ticket)
        other = planned_ticket(Ticket.State.WORK_STARTED)
        DeferredQuestion.objects.filter(pk=question.pk).update(task_session_id=Session.objects.create(ticket=other).pk)
        question.refresh_from_db()
        monkeypatch.setattr(overlay, "ask_ticket_pk", None)

        assert single_question_ticket_id(question) == other.pk


@pytest.mark.django_db(transaction=True)
class TestARunNamesItsTicketInTheEnvOfItsAgentProcess:
    def test_the_options_the_session_opens_with_carry_the_ticket(self) -> None:
        task = guarded_task()
        harness = ToolCallHarness([Call("Bash", {"command": "echo hi"})], hooked=True)

        drive(task, harness)

        assert harness.session._options.env[ROOM_ENV] == str(task.ticket_id)

    def test_without_the_hook_the_env_is_left_as_it_was(self, overlay, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(overlay, "agent_env", None)
        harness = ToolCallHarness([Call("Bash", {"command": "echo hi"})], hooked=True)

        drive(guarded_task(), harness)

        assert ROOM_ENV not in (harness.session._options.env or {})
