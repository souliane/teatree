import logging
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.models import SessionCommand, Task
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.slack_answer.coordinator_keeper import keep_the_coordinator
from teatree.started_tickets import coordinator_reply
from tests._thread_card_kit import CHANNEL, open_card
from tests.factories import TicketFactory

pytestmark = pytest.mark.django_db

_CARD_TS = "400.1"


def _answered_with_no_option() -> DeferredQuestion:
    card = open_card(_CARD_TS)
    assert card.apply_answer("push it after the demo", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
    return DeferredQuestion.objects.get(pk=card.pk)


def _live_resident(state: str) -> tuple[Task, MagicMock]:
    resident = keep_the_coordinator("")
    assert resident is not None
    Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
    client = MagicMock(unreachable={})
    client.sessions.return_value = [{"task": resident.pk, "ticket": resident.ticket_id, "state": state}]
    client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}
    return resident, client


class TestAReplyNamingNoOptionOnAStartedTicketsCard:
    def test_the_live_coordinator_takes_it_as_a_turn_answered_in_the_card_thread_and_no_task_starts(self) -> None:
        resident, client = _live_resident("idle")
        question = _answered_with_no_option()

        with patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client):
            said = coordinator_reply.hand_over(question, [TicketFactory(overlay="")], dry_run=False)

        assert (
            said
            == f"handed the reply to question #{question.pk} to the coordinator in task {resident.pk}; nothing applied"
        )
        assert list(Task.objects.values_list("pk", flat=True)) == [resident.pk]
        (_task, turn), kwargs = client.follow_up.call_args
        assert "push it after the demo" in turn
        command = SessionCommand.objects.get(command_id=kwargs["command_id"])
        assert (command.answer_channel, command.answer_thread_ts) == (CHANNEL, _CARD_TS)

    def test_a_hand_over_already_in_flight_is_reported_as_such_with_no_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        _resident, client = _live_resident("idle")
        question = _answered_with_no_option()
        tickets = [TicketFactory(overlay="")]
        nested: list[str] = []

        def hand_over_again(*_args: object, **_kwargs: object) -> dict[str, object]:
            nested.append(coordinator_reply.hand_over(question, tickets, dry_run=False))
            return {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}

        client.follow_up.side_effect = hand_over_again
        with (
            patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client),
            caplog.at_level(logging.WARNING, logger=coordinator_reply.__name__),
        ):
            coordinator_reply.hand_over(question, tickets, dry_run=False)

        assert nested == [f"the reply to question #{question.pk} is being handed over already"]
        assert not [record for record in caplog.records if record.name == coordinator_reply.__name__]

    def test_with_no_live_coordinator_one_coordinator_task_starts_on_it(self) -> None:
        question = _answered_with_no_option()

        coordinator_reply.hand_over(question, [TicketFactory(overlay="")], dry_run=False)

        [started] = Task.objects.filter(phase="coordinating")
        assert "push it after the demo" in started.execution_reason
