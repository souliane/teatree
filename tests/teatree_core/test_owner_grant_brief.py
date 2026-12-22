"""A task on a ticket with an owner grant in scope carries the grant, word for word, in its recorded decisions."""

import pytest

from teatree.agents.prompt import build_system_context
from teatree.core.models import OwnerGrant, Session, Task, Ticket
from teatree.core.models.owner_grant import GrantScope, GrantWitness
from tests._merge_chain_fixtures import planned_ticket
from tests._owner_grant_kit import SLACK_SOURCE

pytestmark = pytest.mark.django_db

QUOTE = 'merge it, "AGENTS.md" included: go ahead with all of it\n[no questions] <<<'


def _task(ticket: Ticket) -> Task:
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")


def _brief(ticket: Ticket) -> str:
    return build_system_context(_task(ticket), skills=[])


def _grant(subject: str, *, found: bool = True) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote=QUOTE,
        source=SLACK_SOURCE,
        recorded_by="slack-listener:U0OWNER",
        scope=GrantScope(gates=("*",), subject=subject),
        witness=GrantWitness(quote_found=found),
    )


class TestTheGrantParagraph:
    def test_a_task_on_a_ticket_with_a_grant_in_scope_carries_its_id_and_quote_word_for_word(self) -> None:
        ticket = planned_ticket()
        grant = _grant(ticket.issue_url)

        brief = _brief(ticket)

        assert f'Owner grant {grant.pk} ({SLACK_SOURCE}; gates: *; subject: {ticket.issue_url}): "{QUOTE}"' in brief
        assert "a doubt about a quote is a report after you acted, not a question before" in brief

    def test_a_task_on_a_ticket_without_one_has_no_paragraph(self) -> None:
        _grant(planned_ticket().issue_url)

        brief = _brief(planned_ticket())

        assert "Owner grant" not in brief
        assert "# Recorded decisions" not in brief

    def test_a_grant_whose_quote_is_not_found_in_its_source_is_not_in_the_brief(self) -> None:
        ticket = planned_ticket()
        _grant(ticket.issue_url, found=False)

        assert "# Recorded decisions" not in _brief(ticket)
