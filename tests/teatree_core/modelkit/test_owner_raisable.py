"""Owner-card kinds accepted by the durable question entry point."""

from django.test import TestCase

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion


class TestOwnerRaisableDecisions(TestCase):
    def _card(self, decision: AdminDecision) -> QuestionCard:
        return QuestionCard(
            decision=decision,
            checked=("The facts were checked.",),
            blocker="The decision needs the owner.",
            why="The next action depends on this choice.",
            about=CardSubject.factory("The next factory action"),
        )

    def test_every_raisable_decision_records_including_the_product_scope(self) -> None:
        for decision in (
            AdminDecision.CREDENTIALS,
            AdminDecision.MONEY_OR_PLAN,
            AdminDecision.PUBLIC_POST,
            AdminDecision.IRREVERSIBLE,
            AdminDecision.ARCHITECTURE,
            AdminDecision.PRODUCT_SCOPE,
        ):
            with self.subTest(decision=decision):
                row = DeferredQuestion.record("Choose the action?", card=self._card(decision))
                assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION

    def test_legacy_scope_row_remains_readable(self) -> None:
        row = DeferredQuestion.objects.create(
            question="Old scope question?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            evidence=self._card(AdminDecision.PRODUCT_SCOPE).to_evidence(),
        )
        assert QuestionCard.from_row(row.evidence, row.options_json).decision is AdminDecision.PRODUCT_SCOPE
