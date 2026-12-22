"""Chat and non-chat requests for the same work converge on one obligation through the same checked intake."""

from django.test import TestCase

from teatree.core.models import Ticket
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_values import Obligation
from teatree.ops.models.owner_ask_vocabulary import AskOrigin, AskState, EventKind
from teatree.owner_asks.obligations import raise_obligation
from tests._owner_ask_kit import advance_to, core_agrees_on_the_owner, raised_obligation, register_owner, says_and_files

_WORDS = "Rebase the stale review branch onto main."


def _ticket(number: int = 1) -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://gitlab.com/acme/widgets/-/issues/{number}")


class TestTheSameWorkIsOneObligation(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_scanner_raising_what_the_owner_already_asked_reuses_his_ask_and_notes_who_raised_it(self) -> None:
        ticket = _ticket()
        asked = says_and_files(_WORDS, ticket=ticket)

        raised = raise_obligation(
            Obligation(
                origin=AskOrigin.SCANNER,
                requester="review-scanner",
                key="scanner:rebase:1",
                what=f"  {_WORDS}\n",
                ticket=ticket,
            )
        )
        again = raise_obligation(
            Obligation(
                origin=AskOrigin.SCANNER, requester="review-scanner", key="scanner:rebase:1", what=_WORDS, ticket=ticket
            )
        )

        assert raised.pk == again.pk == asked.pk
        assert OwnerAsk.objects.count() == 1
        notes = asked.events.filter(kind=EventKind.ALSO_RAISED, ref="also raised by scanner:review-scanner")
        assert notes.count() == 1
        asked.refresh_from_db()
        assert raised.last_evidence_at == asked.last_evidence_at, "another source asking again is not progress"

    def test_a_key_merged_into_a_standing_ask_is_kept_so_its_replay_after_the_close_files_nothing_new(self) -> None:
        ticket = _ticket()
        asked = says_and_files(_WORDS, ticket=ticket)
        merged = raise_obligation(
            Obligation(origin=AskOrigin.DUTY, requester="watch", key="watch:rebase:1", what=_WORDS, ticket=ticket)
        )
        with core_agrees_on_the_owner():
            advance_to(asked, AskState.ACKNOWLEDGED)

        replayed = raise_obligation(
            Obligation(origin=AskOrigin.DUTY, requester="watch", key="watch:rebase:1", what=_WORDS, ticket=ticket)
        )

        assert merged.pk == replayed.pk == asked.pk
        assert OwnerAsk.objects.count() == 1, "the replayed key opened a second obligation for settled work"

    def test_every_key_one_requester_merges_into_a_standing_ask_is_kept(self) -> None:
        ticket = _ticket()
        asked = says_and_files(_WORDS, ticket=ticket)
        for key in ("watch:rebase:1", "watch:rebase:2"):
            raise_obligation(Obligation(origin=AskOrigin.DUTY, requester="watch", key=key, what=_WORDS, ticket=ticket))
        with core_agrees_on_the_owner():
            advance_to(asked, AskState.ACKNOWLEDGED)

        replayed = raise_obligation(
            Obligation(origin=AskOrigin.DUTY, requester="watch", key="watch:rebase:2", what=_WORDS, ticket=ticket)
        )

        assert replayed.pk == asked.pk
        assert OwnerAsk.objects.count() == 1
        notes = asked.events.filter(kind=EventKind.ALSO_RAISED).values_list("observed", flat=True)
        assert sorted(notes) == ["watch:rebase:1", "watch:rebase:2"]

    def test_the_owner_asking_what_a_peer_already_raised_is_filed_onto_that_obligation(self) -> None:
        ticket = _ticket()
        raised = raise_obligation(
            Obligation(origin=AskOrigin.PEER, requester="coding-peer", key="peer:rebase:1", what=_WORDS, ticket=ticket)
        )

        filed = says_and_files(_WORDS.upper(), ticket=ticket)

        assert filed.pk == raised.pk
        assert OwnerAsk.objects.count() == 1

    def test_the_same_words_on_another_ticket_are_other_work(self) -> None:
        asked = says_and_files(_WORDS, ticket=_ticket(1))

        raised = raise_obligation(
            Obligation(
                origin=AskOrigin.SCANNER,
                requester="review-scanner",
                key="scanner:rebase:2",
                what=_WORDS,
                ticket=_ticket(2),
            )
        )

        assert raised.pk != asked.pk

    def test_two_ticketless_requests_with_the_same_words_stay_apart(self) -> None:
        assert raised_obligation(_WORDS).pk != raised_obligation(_WORDS).pk
