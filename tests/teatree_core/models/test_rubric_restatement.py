"""Restating a rubric records every row it drops and puts the loss in front of the owner.

A restatement replaces the criteria, which is how a checklist can shrink to fit a deadline: the rows that
stood in the way are simply gone and the ticket reads complete. The ledger keeps each dropped row's text and
grade, and one owner-visible waiting item names them, so a shrunk checklist is a decision somebody can see.
"""

from django.test import TestCase

from teatree.core.models import Rubric, Ticket
from teatree.core.models.waiting_item import WaitingItem

_SHA = "a" * 40
_CITATION = "unit: tests/teatree_core/models/test_rubric_restatement.py"


def _ticket() -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)


def _dropped(ticket: Ticket) -> list[dict]:
    ticket.refresh_from_db()
    return list((ticket.extra or {}).get("rubric_dropped") or [])


class TestRestatingARubric(TestCase):
    def test_a_first_population_drops_nothing(self) -> None:
        ticket = _ticket()

        Rubric.populate(ticket, ["AC1", "AC2"])

        assert _dropped(ticket) == []
        assert WaitingItem.objects.count() == 0

    def test_a_dropped_graded_row_is_logged_with_its_text_and_grade_and_put_in_front_of_the_owner(self) -> None:
        ticket = _ticket()
        rubric = Rubric.populate(ticket, ["AC1", "AC2"])
        rubric.criteria.get(text="AC1").record_grade(
            status="pass", grader_identity="cold-reviewer", reviewed_sha=_SHA, rationale=_CITATION
        )

        Rubric.populate(ticket, ["AC2", "AC3"])

        assert [(row["text"], row["status"]) for row in _dropped(ticket)] == [("AC1", "pass")]
        item = WaitingItem.objects.open().get()
        assert "AC1" in item.text
        assert f"Ticket {ticket.pk}" in item.text
        assert "restated" in item.text

    def test_a_dropped_pending_row_is_logged_too(self) -> None:
        ticket = _ticket()
        Rubric.populate(ticket, ["AC1", "AC2"])

        Rubric.populate(ticket, ["AC2"])

        assert [(row["text"], row["status"]) for row in _dropped(ticket)] == [("AC1", "pending")]
        assert WaitingItem.objects.open().count() == 1

    def test_restating_the_same_rows_in_another_order_drops_nothing(self) -> None:
        ticket = _ticket()
        Rubric.populate(ticket, ["AC1", "AC2"])

        Rubric.populate(ticket, ["AC2", "AC1"])

        assert _dropped(ticket) == []
        assert WaitingItem.objects.count() == 0

    def test_every_restatement_adds_to_the_ledger_and_none_erases_an_earlier_entry(self) -> None:
        ticket = _ticket()
        Rubric.populate(ticket, ["AC1", "AC2", "AC3"])
        Rubric.populate(ticket, ["AC2", "AC3"])

        Rubric.populate(ticket, ["AC3"])

        assert [row["text"] for row in _dropped(ticket)] == ["AC1", "AC2"]
        assert WaitingItem.objects.open().count() == 2

    def test_a_dropped_row_names_when_it_was_dropped(self) -> None:
        ticket = _ticket()
        Rubric.populate(ticket, ["AC1", "AC2"])

        Rubric.populate(ticket, ["AC2"])

        assert _dropped(ticket)[0]["dropped_at"]

    def test_a_workstream_reopen_keeps_the_restatement_audit(self) -> None:
        ticket = _ticket()
        Rubric.populate(ticket, ["AC1", "AC2"])
        Rubric.populate(ticket, ["AC2"])
        before = _dropped(ticket)
        assert [(row["text"], row["status"]) for row in before] == [("AC1", "pending")]

        ticket.reopen()
        ticket.save()

        assert _dropped(ticket) == before
        assert WaitingItem.objects.open().count() == 1
