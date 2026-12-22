# test-path: cross-cutting — drives the questions command through the read-before-raise check in teatree.core.answering.
"""``t3 teatree questions record`` shows the owner's earlier answer on the ticket before it raises a repeat card."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase

from teatree.core.answering.earlier_answers import DIFFERS_PREFIX
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models.deferred_question import DeferredQuestion
from tests._owner_channel import POLLER_PACE, POLLER_REPEAT, POLLER_STAND_DOWN, UNRELATED, answered_owner_row
from tests.factories import planned_ticket
from tests.teatree_core.management.commands.test_questions_record_card import _BLOCKER, _OPTIONS, _record

EARLIER = "May I use the deploy credential for this run?"
ANSWER = "Use the vault entry for this run only."
REPEAT = "Could I borrow the deploy token for the build?"


def _flags(why: str, *, decision: str = "credentials") -> tuple[str, ...]:
    return (
        "--subject-title",
        "The deploy credential",
        "--decision",
        decision,
        "--checked",
        "The runbook names no other route.",
        "--why",
        why,
        "--blocker",
        _BLOCKER,
        "--options",
        json.dumps(_OPTIONS),
    )


class TestRecordReadsTheOwnersEarlierAnswer(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(short_description="Deploy with the vault credential")
        answered_owner_row(self.ticket, EARLIER, ANSWER)
        invoking = patch("teatree.core.management.commands.questions.resolve_invoking_ticket")
        invoking.start().return_value = self.ticket
        self.addCleanup(invoking.stop)

    def test_a_reworded_repeat_is_refused_with_the_answer_and_records_no_card(self) -> None:
        code, out, err = _record(REPEAT, *_flags("The build needs a token."))

        assert code == 2
        assert out == ""
        assert ANSWER in err
        assert DIFFERS_PREFIX in err
        assert DeferredQuestion.objects.count() == 1

    def test_a_why_that_states_the_difference_records_the_card(self) -> None:
        code, _out, _err = _record(REPEAT, *_flags(f"{DIFFERS_PREFIX} the build now needs a second host."))

        assert code == 0
        assert DeferredQuestion.objects.filter(question=REPEAT, answered_at__isnull=True).count() == 1


class TestRecordRefusesACardWithNoTicketOnASubjectAnAdminAnswered(TestCase):
    def setUp(self) -> None:
        for question, answer in ((POLLER_STAND_DOWN, "All at once."), (POLLER_PACE, "Keep the pace.")):
            answered_owner_row(None, question, answer, decision=AdminDecision.ARCHITECTURE, ago=timedelta(hours=25))
        invoking = patch("teatree.core.management.commands.questions.resolve_invoking_ticket")
        invoking.start().return_value = None
        self.addCleanup(invoking.stop)

    def _ask(self, question: str) -> tuple[int, str, str]:
        flags = _flags("The earlier plan kept them for resilience.", decision="architecture")
        return _record(question, *flags, "--subject-title", "Pollers after webhooks")

    def test_the_replayed_repeat_is_refused_with_both_answers_and_records_no_card(self) -> None:
        code, out, err = self._ask(POLLER_REPEAT)

        assert (code, out) == (2, "")
        assert "All at once." in err
        assert "Keep the pace." in err
        assert DeferredQuestion.objects.count() == 2

    def test_a_card_on_another_subject_is_recorded(self) -> None:
        code, _out, err = self._ask(UNRELATED)

        assert (code, err) == (0, "")
        assert DeferredQuestion.owner_pending().get().question == UNRELATED


class TestRecordRefusesAnExactRepeatUnderAnotherPlanningMarker(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(short_description="Webhooks replace the pollers")
        self.marker = f"planning:{self.ticket.pk}:pace"
        answered_owner_row(
            self.ticket,
            POLLER_PACE,
            "Keep the pace.",
            decision=AdminDecision.PRODUCT_SCOPE,
            dedupe_marker=self.marker,
            ago=timedelta(days=2),
        )
        invoking = patch("teatree.core.management.commands.questions.resolve_invoking_ticket")
        invoking.start().return_value = self.ticket
        self.addCleanup(invoking.stop)

    def _ask(self, marker: str) -> tuple[int, str, str]:
        flags = _flags("The earlier plan kept them for resilience.", decision="product_scope")
        return _record(POLLER_PACE, *flags, "--subject-title", "Pollers after webhooks", "--dedupe-marker", marker)

    def test_another_marker_is_refused_with_the_answer_and_raises_no_card(self) -> None:
        code, out, err = self._ask(f"planning:{self.ticket.pk}:pace-again")

        assert (code, out) == (2, "")
        assert "Keep the pace." in err
        assert DeferredQuestion.objects.count() == 1

    def test_the_same_marker_hands_the_answer_back(self) -> None:
        code, out, _err = self._ask(self.marker)

        assert code == 0
        assert "Keep the pace." in out
        assert DeferredQuestion.objects.count() == 1
