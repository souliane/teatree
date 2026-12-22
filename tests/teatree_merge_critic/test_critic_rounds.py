import json
import re
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.gates.merge_quality_gate import unmet_items
from teatree.core.modelkit.fix_round_decision import round_bound
from teatree.core.models import DeferredQuestion, PullRequest, Ticket
from teatree.merge_critic.critic_rounds import apply_answers, ask_once, exhausted, failed_heads
from teatree.ops.models import CriticItemWaiver, CriticWaiverError
from tests._card_options import check_offered_choices
from tests._db_failure import database_failure
from tests._merge_chain_fixtures import merge_verdict, planned_ticket

_URL = "https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/99"
_OWNER = "alex.doe"
_WHY = "the redundant tests are the regression pins of two separate incidents"
_FAIL = {"test_value": "FAIL: tests/t.py::test_x REDUNDANT", "cleanliness": "x.py:3"}


def _head(index: int) -> str:
    return f"{index:040x}"


class _Rounds(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)

    def _fail_at(self, *indexes: int) -> None:
        for index in indexes:
            merge_verdict(self.ticket, _head(index), **_FAIL)

    def _answer(self, question: DeferredQuestion, text: str, *, via: str = DeferredQuestion.ResolvedVia.SLACK) -> None:
        DeferredQuestion.objects.filter(pk=question.pk).update(
            answered_at=timezone.now(), answer_text=text, resolved_via=via
        )


class TestThreeFailedHeadsBoundTheRounds(_Rounds):
    def test_three_distinct_heads_failing_one_item_exhaust_it(self) -> None:
        self._fail_at(1, 2, 3)

        assert exhausted(self.ticket, ["test_value", "cleanliness"]) == ["test_value"]
        assert failed_heads(self.ticket, "test_value") == {_head(1), _head(2), _head(3)}

    def test_three_verdicts_at_one_head_are_one_round(self) -> None:
        self._fail_at(1, 1, 1)

        assert exhausted(self.ticket, ["test_value"]) == []

    def test_two_failed_heads_are_not_enough(self) -> None:
        self._fail_at(1, 2)

        assert exhausted(self.ticket, ["test_value"]) == []
        assert round_bound() == 3


class TestTheOwnerIsAskedOnce(_Rounds):
    def test_one_short_question_with_a_waive_option_and_no_second_ask_while_it_is_open(self) -> None:
        self._fail_at(1, 2, 3)

        first = ask_once(self.ticket, "test_value", _URL)
        again = ask_once(self.ticket, "test_value", _URL)

        assert first is not None
        assert again is None
        assert DeferredQuestion.objects.filter(dedupe_marker__startswith="critic-rounds:").count() == 1
        assert first.question.endswith("?")
        assert len(re.sub(r"<[^|>]+\|([^>]*)>", r"\1", first.question)) <= 160
        assert "Waive it" in first.options_json
        assert _URL in first.question

    def test_each_emitted_choice_waives_the_item_or_renews_the_rounds(self) -> None:
        self._fail_at(1, 2, 3)
        question = ask_once(self.ticket, "test_value", _URL)
        assert question is not None

        def check(label: str) -> None:
            self._answer(question, label)
            if label == "Waive it":
                assert apply_answers(_OWNER) == 1
                assert CriticItemWaiver.waived_slugs(self.ticket) == {"test_value"}
                assert apply_answers(_OWNER) == 0
            elif label == "Keep fixing":
                assert apply_answers(_OWNER) == 0
                assert exhausted(self.ticket, ["test_value"]) == []
                self._fail_at(4, 5, 6)
                assert exhausted(self.ticket, ["test_value"]) == ["test_value"]
                second = ask_once(self.ticket, "test_value", _URL)
                assert second is not None
                assert second.dedupe_marker != question.dedupe_marker
            else:
                pytest.fail(f"No review round outcome for {label}")

        check_offered_choices(question, check)


class TestTheCardSaysWhatTheGrantCovers(_Rounds):
    def _merge_requests(self) -> list[str]:
        urls = [_URL, _URL.replace("/99", "/100")]
        for number, url in zip((99, 100), urls, strict=True):
            PullRequest.objects.create(
                ticket=self.ticket, overlay="t3-teatree", url=url, repo="billingapi", iid=str(number)
            )
        return urls

    def test_the_waiver_reaches_every_merge_request_of_the_ticket(self) -> None:
        self._merge_requests()
        verdicts = [merge_verdict(self.ticket, _head(index), **_FAIL) for index in (1, 2)]
        question = ask_once(self.ticket, "test_value", _URL)
        assert question is not None
        self._answer(question, "Waive it")
        assert [unmet_items(verdict) for verdict in verdicts] == [["test_value"], ["test_value"]]

        assert apply_answers(_OWNER) == 1

        assert [unmet_items(verdict) for verdict in verdicts] == [[], []]

    def test_the_card_names_that_reach_in_the_question_and_in_the_waive_option(self) -> None:
        self._fail_at(1, 2, 3)

        question = ask_once(self.ticket, "test_value", _URL)

        assert question is not None
        waive = next(option for option in json.loads(question.options_json) if option["label"] == "Waive it")
        assert "every merge request of this ticket" in question.question
        assert "every merge request of this ticket" in waive["description"]
        assert "only" not in question.question + waive["description"]


class TestAWaiverLetsTheItemPass(_Rounds):
    def test_a_waived_item_is_no_longer_unmet(self) -> None:
        verdict = merge_verdict(self.ticket, _head(1), **_FAIL)
        assert unmet_items(verdict) == ["test_value"]

        CriticItemWaiver.grant(ticket=self.ticket, slug="test_value", approved_by=_OWNER, why=_WHY)

        assert unmet_items(verdict) == []

    def test_a_waiver_for_anything_but_an_llm_merge_item_is_refused(self) -> None:
        for slug in ("security", "done_not_done", "leak", "provenance", "nonsense"):
            with self.subTest(slug=slug), pytest.raises(CriticWaiverError):
                CriticItemWaiver.grant(ticket=self.ticket, slug=slug, approved_by=_OWNER, why=_WHY)

        assert not CriticItemWaiver.objects.exists()

    def test_an_agent_cannot_waive(self) -> None:
        with pytest.raises(CriticWaiverError):
            CriticItemWaiver.grant(ticket=self.ticket, slug="test_value", approved_by="merge-loop", why=_WHY)

    def test_the_answer_waive_it_grants_the_waiver_once(self) -> None:
        self._fail_at(1, 2, 3)
        question = ask_once(self.ticket, "test_value", _URL)
        assert question is not None
        self._answer(question, "Waive it")

        assert apply_answers(_OWNER) == 1
        assert apply_answers(_OWNER) == 0

        waiver = CriticItemWaiver.objects.get()
        assert (waiver.ticket_id, waiver.slug, waiver.approved_by, waiver.question_id) == (
            self.ticket.pk,
            "test_value",
            _OWNER,
            question.pk,
        )

    def test_a_waiver_states_why_and_records_it(self) -> None:
        for why in ("", "   "):
            with self.subTest(why=why), pytest.raises(CriticWaiverError):
                CriticItemWaiver.grant(ticket=self.ticket, slug="test_value", approved_by=_OWNER, why=why)
        assert not CriticItemWaiver.objects.exists()

        CriticItemWaiver.grant(ticket=self.ticket, slug="test_value", approved_by=_OWNER, why=f"  {_WHY}  ")

        assert CriticItemWaiver.objects.get().why == _WHY

    def test_the_answer_waive_it_records_the_question_it_answered_as_the_why(self) -> None:
        self._fail_at(1, 2, 3)
        question = ask_once(self.ticket, "test_value", _URL)
        assert question is not None
        self._answer(question, "Waive it")

        apply_answers(_OWNER)

        why = CriticItemWaiver.objects.get().why
        assert f"question {question.pk}" in why
        assert "Waive it" in why

    def test_only_an_admins_tap_on_the_waiver_waives(self) -> None:
        self._fail_at(1, 2, 3)
        answers = (
            ("Waive it", DeferredQuestion.ResolvedVia.AGENT),
            ("Waive it", DeferredQuestion.ResolvedVia.POLICY),
            ("waiver? no, keep fixing", DeferredQuestion.ResolvedVia.SLACK),
        )
        for text, via in answers:
            with self.subTest(text=text, via=via):
                question = ask_once(self.ticket, "test_value", _URL)
                assert question is not None
                self._answer(question, text, via=via)

                assert apply_answers(_OWNER) == 0
                assert not CriticItemWaiver.objects.exists()

    def test_an_answer_is_not_used_up_while_nobody_can_waive(self) -> None:
        self._fail_at(1, 2, 3)
        question = ask_once(self.ticket, "test_value", _URL)
        assert question is not None
        self._answer(question, "Waive it")

        for owner in ("", "merge-loop"):
            with self.subTest(owner=owner):
                assert apply_answers(owner) == 0
                assert DeferredQuestion.objects.get(pk=question.pk).applied_at is None

        assert apply_answers(_OWNER) == 1
        assert CriticItemWaiver.waived_slugs(self.ticket) == {"test_value"}

    def test_an_answer_whose_waiver_hit_a_locked_database_is_acted_on_by_the_next_scan(self) -> None:
        self._fail_at(1, 2, 3)
        question = ask_once(self.ticket, "test_value", _URL)
        assert question is not None
        self._answer(question, "Waive it")

        with patch.object(CriticItemWaiver, "grant", side_effect=database_failure()):
            assert apply_answers(_OWNER) == 0

        assert not CriticItemWaiver.objects.exists()
        assert apply_answers(_OWNER) == 1
        assert CriticItemWaiver.waived_slugs(self.ticket) == {"test_value"}

    def test_one_answer_that_cannot_be_applied_does_not_hold_back_the_next(self) -> None:
        self._fail_at(1, 2, 3)
        first = ask_once(self.ticket, "test_value", _URL)
        other = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        second = ask_once(other, "test_value", _URL)
        assert first is not None
        assert second is not None
        self._answer(first, "Waive it")
        self._answer(second, "Waive it")
        Ticket.objects.filter(pk=self.ticket.pk).delete()

        assert apply_answers(_OWNER) == 1
        assert CriticItemWaiver.waived_slugs(other) == {"test_value"}

    def test_an_answer_another_scan_claimed_after_the_listing_is_left_to_that_scan(self) -> None:
        self._fail_at(1, 2, 3)
        asked = [
            ask_once(self.ticket, "test_value", _URL),
            ask_once(planned_ticket(Ticket.State.REVIEW_REQUESTED), "test_value", _URL),
        ]
        questions = [question for question in asked if question is not None]
        assert len(questions) == 2
        for question in questions:
            self._answer(question, "Waive it")
        grant = CriticItemWaiver.grant

        def grant_while_another_scan_claims_the_other_answer(**given: Any) -> CriticItemWaiver:
            [other] = [question for question in questions if question.pk != given["question"].pk]
            DeferredQuestion.objects.filter(pk=other.pk).update(applied_at=timezone.now())
            return grant(**given)

        with patch.object(CriticItemWaiver, "grant", side_effect=grant_while_another_scan_claims_the_other_answer):
            assert apply_answers(_OWNER) == 1

        assert CriticItemWaiver.objects.count() == 1

    def test_an_unanswered_question_grants_nothing(self) -> None:
        self._fail_at(1, 2, 3)
        ask_once(self.ticket, "test_value", _URL)

        assert apply_answers(_OWNER) == 0
        assert not CriticItemWaiver.objects.exists()

    def test_the_management_command_grants_and_refuses_the_same_way(self) -> None:
        call_command("critic_waiver", str(self.ticket.pk), "test_value", "--approved-by", _OWNER, "--why", _WHY)

        assert CriticItemWaiver.waived_slugs(self.ticket) == {"test_value"}
        assert CriticItemWaiver.objects.get().why == _WHY
        with pytest.raises(CriticWaiverError):
            call_command("critic_waiver", str(self.ticket.pk), "security", "--approved-by", _OWNER, "--why", _WHY)
