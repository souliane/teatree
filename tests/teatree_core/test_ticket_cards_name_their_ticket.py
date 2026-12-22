"""A card about a ticket names it by title, id or link, and a tap on it is bound to that ticket's URLs."""

import ast
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

import teatree
from teatree.core.intake import ticket_start_approval
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.ticket_card_title import safe_ticket_card_title
from teatree.core.models import DeferredQuestion, PullRequest, Ticket
from teatree.core.models.owner_card_subject import ticket_named
from teatree.core.owner_grant_subjects import question_subjects
from tests._owner_channel import OWNER_CARD

SRC = Path(teatree.__file__).parent
pytestmark = pytest.mark.real_start_gate
ISSUE = "https://gitlab.com/acme/app/-/issues/7"
MERGE_REQUEST = "https://gitlab.com/acme/app/-/merge_requests/12"


def _start_card_line(ticket: Ticket) -> str:
    with patch.object(ticket_start_approval, "free_start_seats", return_value=9):
        ticket_start_approval.start_or_ask(ticket, intent="investigate")
    row = DeferredQuestion.objects.get(dedupe_marker__startswith=f"{ticket_start_approval.MARKER}{ticket.pk}:")
    card = QuestionCard.from_row(row.evidence, row.options_json)
    assert card is not None
    assert card.about is not None
    return card.about.line()


class TestStartCardNamesItsTicket(TestCase):
    def test_two_box_tickets_with_one_title_read_differently(self) -> None:
        first, second = (
            Ticket.objects.create(
                overlay="teatree", repos=["acme/app"], short_description="Self-improve: a loop keeps failing"
            )
            for _ in range(2)
        )

        lines = {_start_card_line(first), _start_card_line(second)}

        assert lines == {
            f"About: ticket {first.pk} (Self-improve: a loop keeps failing) in acme/app",
            f"About: ticket {second.pk} (Self-improve: a loop keeps failing) in acme/app",
        }

    def test_a_ticket_with_an_issue_shows_its_link_and_title(self) -> None:
        ticket = Ticket.objects.create(
            overlay="teatree", repos=["acme/app"], short_description="Fix the login page", issue_url=ISSUE
        )

        assert _start_card_line(ticket) == f"About: <{ISSUE}|Fix the login page>"

    def test_a_ticket_known_only_by_a_closed_merge_request_links_it(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", repos=["acme/app"], short_description="Keep one test slot")
        PullRequest.objects.create(
            ticket=ticket, url=MERGE_REQUEST, repo="acme/app", iid="12", state=PullRequest.State.CLOSED
        )

        assert _start_card_line(ticket) == f"About: <{MERGE_REQUEST}|Keep one test slot>"

    def test_a_ticket_with_no_title_of_its_own_is_named_by_its_recorded_merge_request_title(self) -> None:
        recorded = {"title": "Show the delivery date in the cart (https://gitlab.com/acme/app/-/issues/7)"}
        ticket = Ticket.objects.create(
            overlay="teatree",
            role=Ticket.Role.AUTHOR,
            repos=["acme/app"],
            issue_url=MERGE_REQUEST,
            extra={"prs": {MERGE_REQUEST: recorded}},
        )

        assert ticket_named(ticket) == f"<{MERGE_REQUEST}|Show the delivery date in the cart>"

    def test_the_subject_takes_the_title_of_the_request_it_links(self) -> None:
        closed = "https://gitlab.com/acme/app/-/merge_requests/11"
        ticket = Ticket.objects.create(
            overlay="teatree",
            role=Ticket.Role.AUTHOR,
            repos=["acme/app"],
            issue_url=ISSUE,
            extra={"prs": {closed: {"title": "Keep one test slot"}, MERGE_REQUEST: {"title": "Count the widgets"}}},
        )
        PullRequest.objects.create(ticket=ticket, url=closed, repo="acme/app", iid="11", state=PullRequest.State.CLOSED)
        PullRequest.objects.create(ticket=ticket, url=MERGE_REQUEST, repo="acme/app", iid="12")

        assert ticket_named(ticket) == f"<{MERGE_REQUEST}|Count the widgets>"

    def test_a_title_holding_shorthand_gives_way_to_the_request_title_on_every_reader(self) -> None:
        ticket = Ticket.objects.create(
            overlay="teatree",
            role=Ticket.Role.AUTHOR,
            repos=["acme/app"],
            issue_url=MERGE_REQUEST,
            short_description="Fix the crash on #45",
            extra={"prs": {MERGE_REQUEST: {"title": "Count the widgets"}}},
        )

        assert ticket_named(ticket) == f"<{MERGE_REQUEST}|Count the widgets>"
        assert safe_ticket_card_title(ticket.short_description, ticket.extra, "", url=MERGE_REQUEST) == (
            "Count the widgets"
        )


class TestATapIsBoundToTheTicket(TestCase):
    def test_a_merge_card_recorded_without_a_ticket_carries_the_merge_request_and_its_ticket(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", short_description="Merge it", issue_url=ISSUE)
        PullRequest.objects.create(ticket=ticket, url=MERGE_REQUEST, repo="acme/app", iid="12")
        card = replace(OWNER_CARD, about=CardSubject.merge_request(MERGE_REQUEST, "Merge it"))
        row = DeferredQuestion.record("Merge it?", card=card, composed=True)

        assert question_subjects(row) == [f"question:{row.pk}", MERGE_REQUEST, ISSUE]


def test_no_card_names_a_ticket_with_a_bare_factory_subject() -> None:
    """A card about a ticket takes its subject from ``ticket_subject``, never from a hand-built factory title."""
    found = [
        f"{path.relative_to(SRC)}:{node.lineno}"
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "factory"
            and any(isinstance(name, ast.Name) and "ticket" in name.id for arg in node.args for name in ast.walk(arg))
        )
    ]
    assert found == []


def _spells_the_placeholder_prefix(node: ast.AST) -> bool:
    match node:
        case ast.Call(func=ast.Attribute(attr="startswith"), args=[ast.Constant(value="auto:"), *_]):
            return True
        case ast.keyword(arg="issue_url__startswith", value=ast.Constant(value="auto:")):
            return True
        case ast.JoinedStr(values=[ast.Constant(value="auto:"), *_]):
            return True
    return False


def test_the_placeholder_row_url_is_spelled_in_one_module() -> None:
    """Every maker and reader of a placeholder row goes through ``teatree.core.forge_url``."""
    found = [
        f"{path.relative_to(SRC)}:{node.lineno}"
        for path in SRC.rglob("*.py")
        if path != SRC / "core/forge_url.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _spells_the_placeholder_prefix(node)
    ]
    assert found == []
