"""What settles an owner card the moment it is recorded: a finished subject, a standing order, a rule, or a repeat."""

from typing import TYPE_CHECKING

from teatree.core.modelkit.gate_registry import STANDING_ORDER, get_resolver
from teatree.core.modelkit.owner_stop_misfits import misfit_for
from teatree.core.models.question_repeat import settle_repeat
from teatree.core.models.question_subject import SETTLED_AT_RECORD, finished_subject_reason

if TYPE_CHECKING:
    from teatree.core.modelkit.question_card import QuestionCard
    from teatree.core.models.deferred_question import DeferredQuestion


def settle_at_record(row: "DeferredQuestion", card: "QuestionCard") -> None:
    from teatree.core.models.approval_dial import auto_answer_by_policy

    if reason := finished_subject_reason(row):
        row.mark_stale(reason, resolver_id=SETTLED_AT_RECORD)
        return
    if get_resolver(STANDING_ORDER)(row, card):
        return
    rule = misfit_for(card, row.question)
    if rule and auto_answer_by_policy(row, rule.answer, resolver_id=f"rule:{rule.name}") is not None:
        row.refresh_from_db()
        return
    settle_repeat(row, card)
