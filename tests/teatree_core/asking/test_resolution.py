"""Every settled question row says what settled it, read from its audit trail and never from a new column."""

from django.test import TestCase

from teatree.core.answering.question_coordinator import Delegation, settle_as_agent
from teatree.core.asking.resolution import CardClass, ResolvedBy, card_class, resolution_of
from teatree.core.models import DeferredQuestion
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.question_actions import COORDINATED_AUDIT_ACTION
from tests._owner_channel import OWNER_CARD

ASKED = "Where should I run the billing tests, since this slot has no test database?"


def _internal(question: str = ASKED, marker: str = "") -> DeferredQuestion:
    return DeferredQuestion.record(question, dedupe_marker=marker)


class TestWhatSettledARow(TestCase):
    def test_a_standing_rule_carries_the_rule(self) -> None:
        row = _internal("May this run push to a branch that is not its ticket's?")
        rule = "A run that read other people's text pushes only to its own ticket's branch."
        row.apply_delegated("Do not push", actor="ladder", rule=rule, evidence={})

        resolution = resolution_of(DeferredQuestion.objects.get(pk=row.pk))

        assert resolution is not None
        assert (resolution.resolved_by, resolution.source) == (ResolvedBy.STANDING_RULE, rule)

    def test_an_earlier_answer_carries_the_question_it_reused(self) -> None:
        row = _internal("Which queue should the retry use?")
        delegation = Delegation(
            actor="coordinator",
            rule="Owner answer on question 41",
            evidence={"owner_question": 41},
            action=COORDINATED_AUDIT_ACTION,
        )
        settle_as_agent(row, "The default queue", delegation)

        resolution = resolution_of(DeferredQuestion.objects.get(pk=row.pk))

        assert resolution is not None
        assert (resolution.resolved_by, resolution.source) == (ResolvedBy.EARLIER_ANSWER, "Owner answer on question 41")

    def test_an_admin_answer_names_the_admin(self) -> None:
        row = DeferredQuestion.record("Say this to the colleague in your name?", card=OWNER_CARD)
        answered = row.apply_answer("Say it", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        assert answered is not None
        DeferredQuestionAudit.objects.create(question=answered, action="answered", resolver_id="slack:U0ADMIN2")

        resolution = resolution_of(DeferredQuestion.objects.get(pk=row.pk))

        assert resolution is not None
        assert (resolution.resolved_by, resolution.source) == (ResolvedBy.ADMIN, "U0ADMIN2")

    def test_a_row_the_factory_retired_was_settled_by_the_rule_it_gave(self) -> None:
        row = _internal("Should the stuck reminder keep going?")
        row.mark_stale("the pull-request obligation was settled", resolver_id="pending_pr_settled")

        resolution = resolution_of(DeferredQuestion.objects.get(pk=row.pk))

        assert resolution is not None
        assert (resolution.resolved_by, resolution.source) == (
            ResolvedBy.STANDING_RULE,
            "the pull-request obligation was settled",
        )

    def test_a_note_written_before_the_answer_does_not_name_the_resolver(self) -> None:
        row = DeferredQuestion.record("Spend the extra credit?", card=OWNER_CARD)
        row.mark_escalated("still waiting")
        answered = row.apply_answer("Spend it", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        assert answered is not None
        DeferredQuestionAudit.objects.create(question=answered, action="answered", resolver_id="slack:U0ADMIN1")

        resolution = resolution_of(DeferredQuestion.objects.get(pk=row.pk))

        assert resolution is not None
        assert resolution.source == "U0ADMIN1"

    def test_a_pending_row_has_no_resolution_yet(self) -> None:
        assert resolution_of(_internal()) is None


class TestTheClassOfACard(TestCase):
    def test_the_three_classes_that_may_reach_a_person_and_the_rest(self) -> None:
        def row(decision: str) -> DeferredQuestion:
            return DeferredQuestion(audience=DeferredQuestion.Audience.ADMIN_QUESTION, evidence={"decision": decision})

        assert [card_class(row(decision)) for decision in ("public_post", "money_or_plan", "irreversible")] == [
            CardClass.SPEAK_FOR_AN_ADMIN,
            CardClass.NEW_MONEY,
            CardClass.IRREVERSIBLE,
        ]
        assert card_class(row("credentials")) is CardClass.OTHER
        assert card_class(DeferredQuestion(audience=DeferredQuestion.Audience.INTERNAL)) is None
