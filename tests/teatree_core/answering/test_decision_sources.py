"""A step reads every recorded decision of its ticket before it asks, each with the place it was read from."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.answering.decision_sources import recorded_decisions
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import OwnerGrant
from teatree.core.models.owner_grant import GrantScope, GrantWitness
from tests._overlay_hooks import StubOverlay, stub_overlay
from tests._owner_channel import answered_owner_row
from tests.factories import planned_ticket

_SLACK = "slack:D0OWNER:1730926000.000100"
_DOCUMENT = (("the notes, row D-4", "Retry count removed: inside the change"),)


def _overlay_reading(rows: tuple[tuple[str, str], ...]) -> StubOverlay:
    return stub_overlay(decision_source_lines=lambda _ticket: rows)


class TestEveryRecordedDecisionWithItsSource(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(issue_url="https://example.invalid/work_items/41")
        answered_owner_row(self.ticket, "Which scope?", "The smaller scope.", decision=AdminDecision.PRODUCT_SCOPE)
        answered_owner_row(planned_ticket(), "Another ticket?", "Not this one.", decision=AdminDecision.PRODUCT_SCOPE)
        OwnerGrant.objects.record(
            quote="merge it, no questions",
            source=_SLACK,
            recorded_by="slack-listener:U0OWNER",
            scope=GrantScope(gates=("*",), subject=self.ticket.issue_url),
            witness=GrantWitness(quote_found=True),
        )

    def _read(
        self, rows: tuple[tuple[str, str], ...] = (), kind: AdminDecision | None = None, *, other: bool = False
    ) -> list[tuple[str, str, bool]]:
        ticket = planned_ticket() if other else self.ticket
        with patch(
            "teatree.core.answering.decision_sources.get_overlay_for_ticket", return_value=_overlay_reading(rows)
        ):
            found = recorded_decisions(ticket, kind=kind)
        return [(decision.source, decision.said, decision.owner_recorded) for decision in found]

    def test_the_tickets_own_answers_the_grants_in_scope_and_the_overlays_documents_come_with_their_sources(
        self,
    ) -> None:
        found = self._read(_DOCUMENT)

        assert found[0][0].startswith("card ")
        assert found[0][1:] == ("Which scope? -> The smaller scope.", True)
        assert any(source.startswith("Owner grant") and said == '"merge it, no questions"' for source, said, _ in found)
        assert found[-1] == ("the notes, row D-4", "Retry count removed: inside the change", False)
        assert not any("Another ticket?" in said for _, said, _ in found)

    def test_only_the_owners_answers_and_grants_are_his_recorded_orders_a_document_is_not(self) -> None:
        recorded = {source: owner for source, _, owner in self._read(_DOCUMENT)}

        assert recorded["the notes, row D-4"] is False
        assert [owner for source, owner in recorded.items() if not source.startswith("the notes")] == [True, True]

    def test_a_kind_asks_only_for_its_own_answers_and_no_grant(self) -> None:
        found = self._read(_DOCUMENT, AdminDecision.ARCHITECTURE)

        assert [source for source, _, _ in found] == ["the notes, row D-4"]

    def test_a_ticket_with_nothing_recorded_has_no_decision(self) -> None:
        assert self._read(other=True) == []
