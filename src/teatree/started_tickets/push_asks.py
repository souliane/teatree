"""What a worker's push owes the admins when its checks stopped without a verdict: tried again, then asked."""

import logging
from typing import Final

from teatree.core.asking.ladder import ask
from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.models.question_text import BUTTON_ANSWER_NOTE, DIRECT_OPTION_ANSWER_NOTE, PUSH_WITHOUT_CHECKS
from teatree.core.models.question_text import PUSH_GATES_PREFIX as GATES_PREFIX

ABORTS_KEY: Final = "push_gate_aborts"
WAIVED_KEY: Final = "push_gates_waived"
CHECK_AGAIN: Final = "Run the checks again"
ASK_AT_ABORT: Final = 2
logger = logging.getLogger(__name__)


def answered(row: DeferredQuestion, label: str) -> bool:
    return row.answered_by_an_admin and option_label(row.answer_text).casefold() == label.casefold()


def waiver_answered(row: DeferredQuestion) -> bool:
    if not answered(row, PUSH_WITHOUT_CHECKS):
        return False
    if row.resolved_via == DeferredQuestion.ResolvedVia.OPERATOR:
        return True
    audit = DeferredQuestionAudit.objects.owner_answer(row)
    return (
        audit is not None
        and audit.answer_text == row.answer_text
        and audit.note in {BUTTON_ANSWER_NOTE, DIRECT_OPTION_ANSWER_NOTE}
    )


def _gate_marker(ticket: Ticket, sha: str) -> str:
    return f"{GATES_PREFIX}{ticket.pk}:{sha[:12]}"


def gates_waived(ticket: Ticket, *, branch: str, sha: str) -> bool:
    """The admins said to push this exact head without the checks that never finished."""
    if ((ticket.extra or {}).get(WAIVED_KEY) or {}).get(branch) != sha:
        return False
    answered_cards = DeferredQuestion.objects.filter(dedupe_marker=_gate_marker(ticket, sha), answered_at__isnull=False)
    return any(waiver_answered(row) for row in answered_cards)


def record_gate_abort(ticket: Ticket, *, branch: str, sha: str, detail: str) -> None:
    """The checks of a push stopped without a verdict: the first time the push is tried again later, the second asks."""
    seen = ((ticket.extra or {}).get(ABORTS_KEY) or {}).get(branch) or {}
    count = int(seen.get("count", 0)) + 1 if seen.get("sha") == sha else 1
    ticket.merge_extra(merge_into_dicts={ABORTS_KEY: {branch: {"sha": sha, "count": count}}})
    marker = _gate_marker(ticket, sha)
    if count < ASK_AT_ABORT or DeferredQuestion.objects.filter(dedupe_marker=marker).exists():
        return
    question = "The checks before this push stopped twice: run them again first, or push the branch without them?"
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("The commits are safe in the checkout, and the push waits for an answer.",),
        blocker="Only an admin says whether work may go to the forge without its checks.",
        why="The checks stopped before they could say whether the commits are fine.",
        options=(
            CardOption(
                CHECK_AGAIN, "I run the checks again, and the commits go to the forge once they pass.", recommended=True
            ),
            CardOption(PUSH_WITHOUT_CHECKS, "These commits go to the branch on the forge at once."),
        ),
        about=ticket_subject(ticket),
    ).with_quote(question, detail)
    ask(question, card=card, marker=marker)


def clear_gate_aborts(ticket: Ticket, *, branch: str) -> None:
    if branch in ((ticket.extra or {}).get(ABORTS_KEY) or {}):
        ticket.merge_extra(pop_keys=[(ABORTS_KEY, branch)])
