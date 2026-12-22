"""Only a row on the internal anchor that is positively an admin's own starts with no card; every other row is held."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.factory.report import ReportKind, report
from teatree.core.intake.ticket_start_approval import MARKER, sweep
from teatree.core.models import DeferredQuestion, Directive, Ticket
from teatree.core.models.errors import StartNotApprovedError
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.provenance import Provenance
from teatree.core.models.ticket_start_record import (
    LoopRowKind,
    StartCard,
    StartSource,
    approve_start,
    refuse_start_forever,
    refuse_unapproved_start,
    register_loop_row_kind,
    start_refusal,
    starts_without_approval,
)
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL, slack_conversation_anchor

pytestmark = pytest.mark.real_start_gate

PRODUCT = "https://gitlab.com/example-group/example-product/-/issues/7"
ANCHOR = SYNTHETIC_LOOP_UMBRELLA_URL
NOT_THE_ADMINS = (
    "a colleague's conversation row",
    "a conversation row of the standing kind's look-alike",
    "an unratified directive implementation",
    "an unknown fragment",
    "a fragment with no kind",
    "no fragment at all",
    "a kind that was never allowed",
)
FRAGMENTS = {
    NOT_THE_ADMINS[0]: "#slack=C0COLLEAGUE/1700000000.000100/dm",
    NOT_THE_ADMINS[1]: "#conversation=slack/C0X%2F1/conversation",
    NOT_THE_ADMINS[2]: "#directive-impl=3",
    NOT_THE_ADMINS[3]: "#dream-batch=abc123",
    NOT_THE_ADMINS[4]: "#5",
    NOT_THE_ADMINS[5]: "",
    NOT_THE_ADMINS[6]: "#owner-message-of-someone=4",
}


def _row(fragment: str, *, url: str = "") -> Ticket:
    return Ticket.objects.create(
        issue_url=url or f"{ANCHOR}{fragment}",
        overlay="t3-teatree",
        role=Ticket.Role.AUTHOR,
        repos=["app"],
        short_description="x",
    )


def _start_cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER))


def _directive(*, taint: str) -> Directive:
    directive = Directive.objects.capture("one open MR per repo", source=Directive.Source.CLI)
    Directive.objects.filter(pk=directive.pk).update(taint=taint)
    return directive


class TestOnlyARowKnownToBeTheAdminsOwnStartsWithNoCard(TestCase):
    def test_a_directive_in_an_admins_words_starts_with_no_card_and_no_refusal(self) -> None:
        row = _row(f"#directive={_directive(taint=Provenance.OWNER).pk}")

        assert starts_without_approval(row)
        assert start_refusal(row) is None
        refuse_unapproved_start(row, phase="debugging")
        assert sweep() == 0
        assert _start_cards() == []

    def test_a_row_kind_an_overlay_allowed_starts_for_the_rows_it_says_are_the_admins(self) -> None:
        with patch.dict("teatree.core.models.ticket_start_record._LOOP_ROW_KINDS"):
            register_loop_row_kind("owner-thing", LoopRowKind(lambda pk: pk == 1))
            mine, theirs = _row("#owner-thing=1"), _row("#owner-thing=2")

            assert starts_without_approval(mine)
            assert start_refusal(mine) is None
            assert not starts_without_approval(theirs)
            assert start_refusal(theirs) is not None

    def test_a_key_that_is_not_a_number_is_never_allowed(self) -> None:
        with patch.dict("teatree.core.models.ticket_start_record._LOOP_ROW_KINDS"):
            register_loop_row_kind("owner-thing", LoopRowKind(lambda _pk: True))

            for key in ("", "x", "1x", "-1", "1.5", "\uff11"):
                with self.subTest(key):
                    assert not starts_without_approval(_row(f"#owner-thing={key}"))


class TestEveryOtherRowIsHeldAndKeepsItsCard(TestCase):
    def test_a_row_that_is_not_positively_the_admins_is_held(self) -> None:
        for name, fragment in FRAGMENTS.items():
            with self.subTest(name):
                row = _row(fragment)

                assert not starts_without_approval(row)
                assert start_refusal(row) is not None
                with pytest.raises(StartNotApprovedError):
                    refuse_unapproved_start(row, phase="debugging")

    def test_the_sweep_asks_for_each_held_row_that_is_not_a_conversation_and_never_withdraws_its_card(self) -> None:
        rows = {name: _row(fragment) for name, fragment in FRAGMENTS.items()}
        with patch("teatree.core.intake.ticket_start_approval.free_start_seats", return_value=len(rows)):
            sweep()
            first = {card.pk for card in _start_cards()}
            sweep()

        asked = {card.evidence["start_ticket"] for card in _start_cards()}
        assert asked == {row.pk for row in rows.values() if not row.is_conversation()}
        assert len(asked) >= 4
        assert {card.pk for card in _start_cards()} == first
        assert all(card.is_pending for card in _start_cards())

    def test_a_directive_from_anyone_else_is_held_and_its_ratify_card_is_the_only_question(self) -> None:
        row = _row(f"#directive={_directive(taint=Provenance.PUBLIC).pk}")

        assert start_refusal(row) is not None
        sweep()
        sweep()

        assert _start_cards() == []

    def test_an_unknown_kind_a_non_numeric_key_and_a_foreign_origin_are_each_held_with_their_card(self) -> None:
        foreign = _row(f"#directive={_directive(taint=Provenance.PUBLIC).pk}")
        unknown = _row("#owner-thing=1")
        non_numeric = _row("#directive=abc")
        no_equals = _row("#directive")
        rows = (foreign, unknown, non_numeric, no_equals)

        with patch("teatree.core.intake.ticket_start_approval.free_start_seats", return_value=len(rows)):
            sweep()

        for row in rows:
            assert not starts_without_approval(row)
            assert start_refusal(row) is not None
        assert {card.evidence["start_ticket"] for card in _start_cards()} == {
            row.pk for row in rows if not StartCard.never_raised_for(row)
        }

    def test_a_directive_row_with_no_directive_behind_it_is_held(self) -> None:
        for fragment in ("#directive=99999", "#directive=abc", "#directive="):
            with self.subTest(fragment):
                assert start_refusal(_row(fragment)) is not None

    def test_a_directive_implementation_starts_only_on_the_ratify_card_approval(self) -> None:
        row = _row("#directive-impl=3")
        assert start_refusal(row) is not None

        approve_start(row, by="slack:U0ADMIN", source=StartSource.RATIFY_CARD)

        assert start_refusal(row) is None

    def test_a_conversation_row_of_a_colleague_is_held_with_no_card_as_before(self) -> None:
        row = _row("", url=slack_conversation_anchor(channel="C0COLLEAGUE", slack_ts="1700000000.000100"))

        assert row.is_conversation()
        assert start_refusal(row) == f"ticket {row.pk} is held: its start card is not raised yet"
        sweep()
        assert _start_cards() == []


class TestTheSweepWithdrawsACardOnlyForARowThatIsPositivelyExempt(TestCase):
    def test_a_card_out_for_a_row_that_became_the_admins_own_is_withdrawn_and_a_held_rows_card_stays(self) -> None:
        directive = _directive(taint=Provenance.PUBLIC)
        row, other = _row(f"#directive={directive.pk}"), _row("#dream-batch=abc")
        with patch("teatree.core.intake.ticket_start_approval.free_start_seats", return_value=2):
            sweep()
        DeferredQuestion.objects.create(
            question="May I start this ticket?", dedupe_marker=f"{MARKER}{row.pk}:1", evidence={"start_ticket": row.pk}
        )
        assert {card.evidence["start_ticket"] for card in _start_cards() if card.is_pending} == {row.pk, other.pk}
        Directive.objects.filter(pk=directive.pk).update(taint=Provenance.OWNER)

        with patch("teatree.core.intake.ticket_start_approval.free_start_seats", return_value=2):
            assert sweep() == 0

        pending = {card.evidence["start_ticket"] for card in _start_cards() if card.is_pending}
        assert pending == {other.pk}

    def test_a_report_of_a_card_not_raised_clears_once_the_row_is_the_admins_own(self) -> None:
        directive = _directive(taint=Provenance.PUBLIC)
        row = _row(f"#directive={directive.pk}")
        report(ReportKind.START_CARD_NOT_RAISED, subject=str(row.pk), summary="no start card could be raised")
        Directive.objects.filter(pk=directive.pk).update(taint=Provenance.OWNER)

        sweep()

        assert not KnownIssue.objects.filter(kind=ReportKind.START_CARD_NOT_RAISED, resolved_at__isnull=True).exists()

    def test_an_admins_never_on_an_exempt_row_still_holds_it(self) -> None:
        row = _row(f"#directive={_directive(taint=Provenance.OWNER).pk}")

        refuse_start_forever(row, by="slack:U0ADMIN")

        assert start_refusal(row) == f"an admin answered never on ticket {row.pk}; it is not started again"


class TestAProductTicketKeepsItsStartApproval(TestCase):
    def test_a_product_ticket_is_held_and_gets_its_card(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=PRODUCT, overlay="t3-teatree", role=Ticket.Role.AUTHOR, repos=["example-group/example-product"]
        )

        assert not starts_without_approval(ticket)
        assert start_refusal(ticket) is not None
        with pytest.raises(StartNotApprovedError):
            refuse_unapproved_start(ticket, phase="debugging")
        assert sweep() == 1
        [card] = _start_cards()
        assert card.evidence["start_ticket"] == ticket.pk

    def test_a_product_ticket_starts_after_its_yes_as_before(self) -> None:
        ticket = Ticket.objects.create(issue_url=PRODUCT, overlay="t3-teatree", role=Ticket.Role.AUTHOR)

        approve_start(ticket, by="slack:U0ADMIN", source=StartSource.CARD)

        assert start_refusal(ticket) is None

    def test_an_address_that_only_looks_like_the_anchor_is_held(self) -> None:
        directive = _directive(taint=Provenance.OWNER)
        lookalikes = (
            f"{ANCHOR}1#directive={directive.pk}",
            f"{ANCHOR}/extra#directive={directive.pk}",
            f"https://t3.invalid/factory/loop/issues/2#directive={directive.pk}",
            f"https://github.com/someone/else/issues/1#directive={directive.pk}",
        )
        for lookalike in lookalikes:
            with self.subTest(lookalike):
                ticket = Ticket.objects.create(issue_url=lookalike, overlay="t3-teatree", role=Ticket.Role.AUTHOR)

                assert not starts_without_approval(ticket)
                assert start_refusal(ticket) is not None
