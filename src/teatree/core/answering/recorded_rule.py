"""Apply an owner's recorded rule to the one card shape it covers; every other card stays their tap.

The harness checks what no table entry can vouch for (an owner card, not an action, an architecture
decision), then the entry binds the producer, its exact options and its one answer.
"""

from collections.abc import Sequence

from teatree.core.answering.question_coordinator import Delegation, settle_as_agent
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.recorded_rule import RecordedRule
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_actions import RECORDED_RULE_ACTION, is_action_question


class RecordedRuleRefusedError(Exception):
    """The reason a recorded rule does not cover this card."""


def _owner_only_reason(row: DeferredQuestion, card: QuestionCard) -> str | None:
    if is_action_question(row):
        return "an action card needs the owner's own tap"
    if card.decision is not AdminDecision.ARCHITECTURE:
        return f"a {card.decision.value} card is the owner's to decide, or a recorded owner grant's"
    return None


def _mismatch_reason(card: QuestionCard, rule: RecordedRule, answer: str) -> str | None:
    if card.options != rule.options:
        return "the card's options differ from the ones the rule recorded"
    if answer.strip().casefold() != rule.answer.casefold():
        return f"the rule records {rule.answer!r}, not {answer!r}"
    return None


def _rule_or_reason(row: DeferredQuestion, answer: str, rules: Sequence[RecordedRule]) -> RecordedRule | str:
    card = QuestionCard.from_row(row.evidence, row.options_json)
    if card is None:
        return "not an owner card with a decision"
    if reason := _owner_only_reason(row, card):
        return reason
    rule = next((rule for rule in rules if row.dedupe_marker.startswith(rule.marker_prefix)), None)
    if rule is None:
        return "no recorded rule covers this card"
    if reason := _mismatch_reason(card, rule, answer):
        return reason
    if not rule.still_holds(row.dedupe_marker):
        return "the condition the rule rests on no longer holds"
    return rule


def apply_recorded_rule(
    question_id: int, answer: str, *, rules: Sequence[RecordedRule], session_id: str, resolver_id: str
) -> DeferredQuestion:
    """Resolve *question_id* as the agent surface with the answer a rule records, or raise why it cannot."""
    row = DeferredQuestion.pending().filter(pk=question_id).first()
    if row is None:
        message = "question is missing or already settled"
        raise RecordedRuleRefusedError(message)
    rule = _rule_or_reason(row, answer, rules)
    if isinstance(rule, str):
        raise RecordedRuleRefusedError(rule)
    delegation = Delegation(
        actor=resolver_id,
        rule=f"Recorded rule {rule.key}, applied in session {session_id}",
        evidence={"recorded_rule": rule.key, "session": session_id},
        action=RECORDED_RULE_ACTION,
    )
    resolved = settle_as_agent(row, rule.answer, delegation)
    if resolved is None:
        message = "question was settled by someone else first"
        raise RecordedRuleRefusedError(message)
    return resolved
