"""The coordinator's brief lists the open owner asks as a pointer and a short redacted summary, never their words."""

from django.test import TestCase

from teatree.agents.coordinating_phase_block import coordinating_phase_lines
from teatree.core.models import Session, Task, Ticket
from teatree.ops.models.owner_ask_vocabulary import AskState
from teatree.owner_asks.report import COORDINATOR_ASKS
from tests._owner_ask_kit import advance_to, core_agrees_on_the_owner, filed_ask, register_owner, summary_of

OVERLAY = "t3-teatree"
WORDS = "Keep one Slack thread per merge request and stop opening a new one for every answer."


def _brief() -> str:
    conversation = Ticket.objects.create(overlay=OVERLAY, state=Ticket.State.NOT_STARTED)
    task = Task.objects.create(
        ticket=conversation,
        session=Session.objects.create(ticket=conversation, agent_id="coordinating"),
        phase="coordinating",
        status=Task.Status.CLAIMED,
        execution_reason="[question] Owner Slack message",
        slack_origin={"asker_level": "admin"},
    )
    return "\n".join(coordinating_phase_lines(task))


class TestTheCoordinatorSeesTheOpenAsks(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_an_open_ask_appears_with_its_id_state_summary_and_the_command_that_shows_it(self) -> None:
        ask = filed_ask(WORDS)

        brief = _brief()

        assert f"ask:{ask.pk} | asked |" in brief
        assert summary_of(WORDS) in brief
        assert "t3 teatree asks show <id>" in brief
        assert WORDS not in brief

    def test_a_closed_ask_is_not_listed_and_no_ask_says_so(self) -> None:
        with core_agrees_on_the_owner():
            closed = advance_to(filed_ask(WORDS), AskState.ACKNOWLEDGED)

        brief = _brief()

        assert f"ask:{closed.pk} " not in brief
        assert "Open owner asks: none (read ok)" in brief

    def test_at_most_ten_are_listed_and_the_rest_are_counted(self) -> None:
        for number in range(COORDINATOR_ASKS + 2):
            filed_ask(f"{WORDS} number {number}")

        brief = _brief()

        assert brief.count(" | asked | ") == COORDINATOR_ASKS
        assert "2 more open asks not listed" in brief
