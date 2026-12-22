"""A PR chip must say something an operator can act on.

The chip is the board's answer to "what are this ticket's PRs". It rendered the FSM
slug verbatim — ``review_requested`` — and gave every chip the same styling, so a
merged PR, a PR waiting on review and a PR closed without merging were three
identical-looking chips distinguished only by a lowercase token with an underscore
in it. The row already carries a human label for its state; the chip should use it,
and should carry the state as a class so the three read apart at a glance.
"""

from django.urls import reverse

from teatree.core.models import MergeVoid, PullRequest, Ticket
from teatree.dash.selectors import build_kanban_columns, pr_chip
from teatree.dash.ticket_detail import build_ticket_detail
from tests.factories import PullRequestFactory, TicketFactory
from tests.teatree_dash.ac_markup import badges
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase
from tests.void_merge_fixtures import SLUG, landed_ticket, void_pr

State = Ticket.State
_LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}


def _chips(ticket: Ticket) -> tuple:
    board = build_kanban_columns()
    for group in board.groups:
        for column in group.columns:
            for card in column.cards:
                if card.ticket_id == ticket.pk:
                    return card.pr_chips
    return ()


class ChipCarriesAHumanStateTestCase(TestCase):
    def test_the_builder_labels_a_row_directly(self) -> None:
        ticket = TicketFactory(state=State.PR_OPENED)
        row = PullRequestFactory(ticket=ticket, repo="acme-org/backend", iid="6", state=PullRequest.State.MERGED)
        chip = pr_chip(row, MergeVoid.objects.voided_refs())
        assert (chip.repo, chip.iid, chip.state, chip.label) == ("acme-org/backend", "6", "merged", "Merged")

    def test_a_review_requested_chip_reads_as_words_not_a_slug(self) -> None:
        ticket = TicketFactory(state=State.PR_OPENED)
        PullRequestFactory(ticket=ticket, repo="acme-org/backend", iid="7", state=PullRequest.State.REVIEW_REQUESTED)
        chip = _chips(ticket)[0]
        assert chip.label == "Review requested"
        assert chip.state == PullRequest.State.REVIEW_REQUESTED

    def test_a_closed_chip_is_labelled_closed(self) -> None:
        ticket = TicketFactory(state=State.PR_OPENED)
        PullRequestFactory(ticket=ticket, repo="acme-org/backend", iid="8", state=PullRequest.State.CLOSED)
        assert _chips(ticket)[0].label == "Closed"

    def test_an_unknown_state_falls_back_to_the_raw_value(self) -> None:
        ticket = TicketFactory(state=State.PR_OPENED)
        row = PullRequestFactory(ticket=ticket, repo="acme-org/backend", iid="9")
        PullRequest.objects.filter(pk=row.pk).update(state="something_new")
        assert _chips(ticket)[0].label == "something_new"


class ChipStatesReadApartOnTheBoardTestCase(TestCase):
    def test_a_merged_chip_carries_its_state_as_a_class(self) -> None:
        ticket = TicketFactory(state=State.PR_OPENED)
        PullRequestFactory(ticket=ticket, repo="acme-org/backend", iid="7", state=PullRequest.State.MERGED)
        body = self.client.get(reverse("dash:board_lifecycle"), **_LOOPBACK).content.decode()
        assert any(word.startswith("acme-org/backend!7") and tone == "ok" for word, _v, tone, _t in badges(body))
        assert "Merged" in body

    def test_an_open_chip_carries_its_own_class(self) -> None:
        ticket = TicketFactory(state=State.PR_OPENED)
        PullRequestFactory(ticket=ticket, repo="acme-org/backend", iid="7", state=PullRequest.State.OPEN)
        body = self.client.get(reverse("dash:board_lifecycle"), **_LOOPBACK).content.decode()
        assert any(word.startswith("acme-org/backend!7") and tone == "neutral" for word, _v, tone, _t in badges(body))

    def test_the_slug_never_reaches_the_page(self) -> None:
        ticket = TicketFactory(state=State.PR_OPENED)
        PullRequestFactory(ticket=ticket, repo="acme-org/backend", iid="7", state=PullRequest.State.REVIEW_REQUESTED)
        body = self.client.get(reverse("dash:board_lifecycle"), **_LOOPBACK).content.decode()
        assert "· review_requested" not in body
        assert "· Review requested" in body


class AVoidedMergeReadsAsVoidedTestCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ticket = landed_ticket()
        void_pr()

    def test_the_board_card_and_the_drawer_both_say_merge_voided(self) -> None:
        drawer = build_ticket_detail(self.ticket.pk).pr_chips

        for chip in (_chips(self.ticket)[0], drawer[0]):
            assert (chip.repo, chip.iid, chip.state, chip.label) == (SLUG, "41", "voided", "Merge voided")

    def test_a_chip_for_another_pr_on_the_same_board_is_unchanged(self) -> None:
        other = TicketFactory(state=State.PR_OPENED)
        PullRequestFactory(ticket=other, repo=SLUG, iid="42", url=f"https://github.com/{SLUG}/pull/42")

        assert _chips(other)[0].label == "Open"
