"""A loop row of the default overlay starts with no start card only when an admin's own words made it."""

import ast
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.intake.ticket_start_approval import MARKER, sweep
from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.models.errors import StartNotApprovedError
from teatree.core.models.ticket_start_record import (
    SelfRepair,
    refuse_unapproved_start,
    start_refusal,
    starts_without_approval,
)
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.ops.models.owner_ask_dispatch import ASK_ROW_KIND, FILING_ROW_KIND, OwnerAskDispatch
from teatree.ops.models.owner_ask_message import MESSAGE_ROW_KIND, Origin, OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import AskSource
from teatree.owner_asks.owner_ask_pointer import fingerprint_of
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests._owner_ask_kit import filed_ask, owner_says, raised_obligation, register_owner, switch_loop

pytestmark = pytest.mark.real_start_gate


def _row(kind: str, pk: int) -> Ticket:
    return Ticket.objects.create(
        issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{kind}={pk}",
        overlay=FACTORY_OVERLAY,
        role=Ticket.Role.AUTHOR,
        repos=["app"],
        short_description=f"{kind} {pk}",
    )


def _colleague_message() -> OwnerAskMessage:
    colleague = Operator.objects.create(
        gitlab_handle="colleague", slack_id="U0COLLEAGUE", role=OperatorRole.COLLABORATOR
    )
    return OwnerAskMessage.objects.capture(
        fingerprint=fingerprint_of("please do it"),
        source=AskSource.SLACK_DM,
        durable_key="slack:t3-teatree:1.000100",
        asker=colleague,
        origin=Origin(),
    )


def _start_cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER))


def _starts(row: Ticket) -> None:
    assert starts_without_approval(row)
    assert start_refusal(row) is None
    refuse_unapproved_start(row, phase="debugging")


def _is_held(row: Ticket) -> None:
    assert not starts_without_approval(row)
    assert start_refusal(row) is not None
    with pytest.raises(StartNotApprovedError):
        refuse_unapproved_start(row, phase="debugging")


class TestAnOwnerAskRowStartsWithNoCardOnlyWhenTheAdminRaisedItOrTheFactorysLoops(TestCase):
    def setUp(self) -> None:
        register_owner()
        switch_loop(on=True)

    def test_a_row_of_an_ask_the_admin_raised_starts_with_no_card(self) -> None:
        row = _row(ASK_ROW_KIND, filed_ask().pk)

        _starts(row)
        assert sweep() == 0
        assert _start_cards() == []

    def test_a_row_of_an_ask_a_peer_raised_is_held_and_gets_its_card(self) -> None:
        row = _row(ASK_ROW_KIND, raised_obligation(origin="peer").pk)

        _is_held(row)
        with patch("teatree.core.intake.concurrency.INTAKE_TICKET_BUDGET", 1):
            assert sweep() == 1
        assert len(_start_cards()) == 1

    def test_a_row_of_an_ask_a_scanner_or_a_duty_raised_is_held_until_it_starts_as_the_factorys_repair(self) -> None:
        rows = [_row(ASK_ROW_KIND, raised_obligation(origin=origin).pk) for origin in ("scanner", "duty")]

        for row in rows:
            with self.subTest(row.issue_url):
                _is_held(row)
        assert sweep() == 0
        assert _start_cards() == []

    def test_a_row_of_an_ask_that_does_not_exist_is_held(self) -> None:
        _is_held(_row(ASK_ROW_KIND, filed_ask().pk + 1000))

    def test_a_row_of_an_ask_whose_admin_is_no_longer_active_is_held(self) -> None:
        ask = filed_ask()
        Operator.objects.filter(pk=ask.asker_id).update(active=False)

        _is_held(_row(ASK_ROW_KIND, ask.pk))

    def test_the_row_the_dispatch_makes_for_an_ask_follows_who_raised_it(self) -> None:
        mine, theirs = filed_ask(), raised_obligation(origin="scanner")

        OwnerAskDispatch.objects.enqueue(mine)
        OwnerAskDispatch.objects.enqueue(theirs)

        _starts(Ticket.objects.get(issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{ASK_ROW_KIND}={mine.pk}"))
        _is_held(Ticket.objects.get(issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{ASK_ROW_KIND}={theirs.pk}"))
        assert SelfRepair.filed(
            Ticket.objects.get(issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{ASK_ROW_KIND}={theirs.pk}")
        )


class TestAnOwnerMessageRowStartsOnlyWhenAnAdminSentTheMessage(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_row_of_a_message_an_admin_sent_starts_with_no_card(self) -> None:
        row = _row(MESSAGE_ROW_KIND, owner_says().pk)

        _starts(row)
        assert sweep() == 0
        assert _start_cards() == []

    def test_a_row_of_a_message_someone_else_sent_is_held_and_gets_its_card(self) -> None:
        row = _row(MESSAGE_ROW_KIND, _colleague_message().pk)

        _is_held(row)
        assert sweep() == 1
        [card] = _start_cards()
        assert card.evidence["start_ticket"] == row.pk

    def test_a_card_out_for_a_row_that_proves_the_admins_own_is_withdrawn_and_a_peers_card_stays(self) -> None:
        message = owner_says()
        Operator.objects.filter(pk=message.asker_id).update(active=False)
        legacy, peer = _row(MESSAGE_ROW_KIND, message.pk), _row(ASK_ROW_KIND, raised_obligation(origin="peer").pk)
        with patch("teatree.core.intake.ticket_start_approval.free_start_seats", return_value=2):
            sweep()
        assert {card.evidence["start_ticket"] for card in _start_cards() if card.is_pending} == {legacy.pk, peer.pk}
        Operator.objects.filter(pk=message.asker_id).update(active=True)

        with patch("teatree.core.intake.ticket_start_approval.free_start_seats", return_value=2):
            assert sweep() == 0

        assert {card.evidence["start_ticket"] for card in _start_cards() if card.is_pending} == {peer.pk}

    def test_a_row_of_a_message_that_does_not_exist_is_held(self) -> None:
        _is_held(_row(MESSAGE_ROW_KIND, owner_says().pk + 1000))

    def test_a_row_of_a_message_whose_admin_is_no_longer_active_is_held(self) -> None:
        message = owner_says()
        Operator.objects.filter(pk=message.asker_id).update(active=False)

        _is_held(_row(MESSAGE_ROW_KIND, message.pk))

    def test_a_row_of_an_unknown_kind_is_held_even_when_its_number_is_an_admins_message(self) -> None:
        _is_held(_row("owner-message-copy", owner_says().pk))


class TestAFilingRowStartsOnlyWhenAnAdminSentTheMessage(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_row_of_a_message_an_admin_sent_starts_with_no_card(self) -> None:
        owner_says()

        _starts(_row(FILING_ROW_KIND, owner_says().pk))

    def test_a_row_of_a_message_someone_else_sent_is_held(self) -> None:
        owner_says()

        _is_held(_row(FILING_ROW_KIND, _colleague_message().pk))


SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
RECORD_HOME = "core/models/ticket_start_record.py"
REGISTRARS = {"ops/models/owner_ask_dispatch.py", "ops/models/owner_ask_message.py"}


def _names_a_call(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == name
        for node in ast.walk(tree)
    )


def _callers_of(name: str) -> set[str]:
    return {
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "migrations" not in path.parts and _names_a_call(ast.parse(path.read_text(encoding="utf-8")), name)
    }


def test_only_these_modules_say_who_made_a_kind_of_loop_row() -> None:
    callers = _callers_of("register_loop_row_kind")

    assert callers == REGISTRARS, f"a kind of loop row is registered from an unlisted place: {callers}"
