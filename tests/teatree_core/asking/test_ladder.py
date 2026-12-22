"""One ask: a card for a kind on the closed list, else a fixed default on a row the ladder made itself.

Every decision is on the list today; the default path is tested with the two kinds the admins may still take off it.
"""

import dataclasses
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.asking import ladder
from teatree.core.asking.defaults import NOTHING_CHANGES, Default
from teatree.core.asking.ladder import LADDER_RESOLVER, Outcome, ask, record_internal
from teatree.core.factory.report import ReportKind, row_fingerprint
from teatree.core.modelkit.owner_decision import AdminDecision, delegable_decision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion
from teatree.core.models.deferred_question import DeferredQuestionAudit, DeferredQuestionError
from teatree.core.models.known_issue import KnownIssue
from teatree.types import AdminCardKind, card_kind
from tests._owner_channel import OWNER_CARD
from tests.teatree_core._reporting_surface import open_surface

QUESTION = "Which way should the factory take?"
#: Markers of a producer whose cards open with no kind of the table.
NO_KIND = "producer-ask:"
ADVISED = (CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is."))


#: The decisions whose cards would take the default if the admins took them off the list (their card waits).
OFF_THE_LIST = frozenset(decision for decision in AdminDecision if delegable_decision(decision))


def _card(decision: AdminDecision, *, options: tuple[CardOption, ...] = ADVISED) -> QuestionCard:
    return dataclasses.replace(OWNER_CARD, decision=decision, options=options)


def _kind_without_the_two(marker: str, decision: object = None) -> AdminCardKind | None:
    return card_kind(marker) if decision in OFF_THE_LIST else card_kind(marker, decision)


@pytest.fixture
def _off_the_list() -> Iterator[None]:
    with patch.object(ladder, "card_kind", _kind_without_the_two):
        yield


class TestAnAllowedKind(TestCase):
    def test_a_hard_limit_decision_is_recorded_as_an_admin_card(self) -> None:
        asked = ask(QUESTION, card=_card(AdminDecision.CREDENTIALS), marker=f"{NO_KIND}1")

        assert asked.outcome is Outcome.CARDED
        assert asked.row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert asked.row.answered_at is None

    def test_a_table_marker_is_a_card_whatever_its_decision(self) -> None:
        asked = ask(QUESTION, card=_card(AdminDecision.PRODUCT_SCOPE), marker=f"{AdminCardKind.START}9")

        assert asked.outcome is Outcome.CARDED
        assert asked.row.audience == DeferredQuestion.Audience.ADMIN_QUESTION

    def test_an_architecture_or_product_scope_ask_is_an_admin_card_as_on_main(self) -> None:
        for number, decision in enumerate(OFF_THE_LIST, start=30):
            asked = ask(QUESTION, card=_card(decision), marker=f"{NO_KIND}{number}")

            assert (asked.outcome, asked.row.audience) == (Outcome.CARDED, DeferredQuestion.Audience.ADMIN_QUESTION)


@pytest.mark.usefixtures("_off_the_list")
class TestAKindOutsideTheList(TestCase):
    @pytest.fixture(autouse=True)
    def _reporting(self) -> Iterator[None]:
        for _clock, recorder in open_surface():
            self.events = recorder.events
            yield

    def test_it_is_never_a_card(self) -> None:
        asked = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}2")

        assert asked.outcome is Outcome.DEFAULTED
        assert asked.row.audience == DeferredQuestion.Audience.INTERNAL

    def test_the_answer_is_the_fixed_nothing_changes_never_the_cards_own_recommendation(self) -> None:
        asked = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}3")

        assert asked.text == asked.row.answer_text == NOTHING_CHANGES
        assert asked.row.answer_text != "Yes"

    def test_a_card_with_no_option_takes_the_same_fixed_answer(self) -> None:
        asked = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE, options=()), marker=f"{NO_KIND}4")

        assert asked.text == NOTHING_CHANGES

    def test_a_defaulted_answer_is_no_admin_decision_for_any_reader(self) -> None:
        asked = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}5")

        assert asked.row.resolved_via == DeferredQuestion.ResolvedVia.AGENT
        assert asked.row.resolved_via not in DeferredQuestion.OWNER_CHANNELS
        assert not asked.row.answered_on_owner_channel

    def test_the_default_is_written_to_the_audit_table_with_actor_and_rule(self) -> None:
        asked = ask(QUESTION, card=_card(AdminDecision.PRODUCT_SCOPE), marker=f"{NO_KIND}6")

        audit = DeferredQuestionAudit.objects.filter(question=asked.row, action="answered").get()
        assert audit.resolver_id == f"agent:{LADDER_RESOLVER}"
        assert "nothing changes" in audit.note

    def test_the_decision_is_one_warning_row_with_ids_only_and_no_event(self) -> None:
        asked = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}7")

        issue = KnownIssue.objects.get(kind=ReportKind.DEFAULT_APPLIED)
        assert issue.fingerprint == row_fingerprint(ReportKind.DEFAULT_APPLIED, str(asked.row.pk))
        assert issue.severity == KnownIssue.Severity.WARNING
        assert QUESTION not in issue.summary
        assert self.events == []

    def test_the_producers_own_default_wins_over_the_fallback(self) -> None:
        own = Default("A halted ticket: look into it first.", "Investigate")

        asked = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}8", default=own)

        assert asked.text == "Investigate"

    def test_asking_again_returns_the_settled_row_and_settles_nothing_twice(self) -> None:
        first = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}9")
        again = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}9")

        assert again.outcome is Outcome.SETTLED
        assert again.row == first.row
        assert DeferredQuestionAudit.objects.filter(question=first.row, action="answered").count() == 1


@pytest.mark.usefixtures("_off_the_list")
class TestAMarkerThatBelongsToAnAdminQuestion(TestCase):
    marker = f"{NO_KIND}20"

    def _admin_card(self) -> DeferredQuestion:
        return ask(QUESTION, card=_card(AdminDecision.CREDENTIALS), marker=self.marker).row

    def _refused(self) -> None:
        with pytest.raises(DeferredQuestionError, match="that marker belongs to an admin question"):
            ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=self.marker)

    def test_a_pending_admin_card_with_the_same_marker_is_never_answered(self) -> None:
        card = self._admin_card()

        self._refused()

        card.refresh_from_db()
        assert (card.answered_at, card.dismissed_at, card.resolved_via) == (None, None, "")
        assert DeferredQuestion.objects.filter(dedupe_marker=self.marker).count() == 1
        assert not DeferredQuestionAudit.objects.filter(question=card).exists()

    def test_an_answered_admin_card_with_the_same_marker_refuses_too(self) -> None:
        card = self._admin_card()
        card.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        self._refused()

        assert DeferredQuestion.objects.filter(dedupe_marker=self.marker).count() == 1

    def test_a_dismissed_admin_card_with_the_same_marker_refuses_too(self) -> None:
        self._admin_card().mark_stale("the work it asked about is done")

        self._refused()

        assert DeferredQuestion.objects.filter(dedupe_marker=self.marker).count() == 1

    def test_a_pending_internal_row_of_another_producer_is_returned_and_left_unanswered(self) -> None:
        foreign = record_internal(QUESTION, dedupe_marker=f"{NO_KIND}21")

        asked = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}21")

        foreign.refresh_from_db()
        assert asked.row == foreign
        assert foreign.answered_at is None

    def test_the_default_never_answers_a_row_it_did_not_record_in_this_call(self) -> None:
        card = self._admin_card()

        with patch.object(ladder, "record_internal", return_value=card):
            asked = ask(QUESTION, card=_card(AdminDecision.ARCHITECTURE), marker=f"{NO_KIND}22")

        card.refresh_from_db()
        assert asked.row == card
        assert card.answered_at is None


class TestAnInternalQuestion(TestCase):
    def test_it_carries_no_card_and_never_reaches_an_admin(self) -> None:
        row = record_internal("Can the worker supply the recorded plan?", dedupe_marker="esc:1")

        assert row.audience == DeferredQuestion.Audience.INTERNAL
