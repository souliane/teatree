"""Readers for standalone cards, available whichever overlay raised the question."""

from teatree.core.answering.appliers import AnswerReader, OutsideWriteWindow, ReadElsewhere
from teatree.core.answering.card_order import hand_decision_to_coordinator
from teatree.core.answering.coordinator_actions import WORK_REQUEST_MARKER
from teatree.core.answering.held_call import MARKER as HELD_CALL_MARKER
from teatree.core.answering.held_call import apply_held_call_answer
from teatree.core.answering.standing_order import PARKED_MARKER_PREFIX
from teatree.core.asking.decision_markers import (
    AGENT_RUN,
    COORDINATOR_RUN,
    CRITICAL_WORKFLOW_PREFIX,
    INERT_GATE_PREFIX,
    REFUSAL_MARKER_PREFIX,
    REVIEW_HELD_PREFIX,
    decision_prefix,
)
from teatree.core.factory import held_review_card, parked_ticket_decision
from teatree.core.factory.recipe_approval import RECIPE_APPROVAL_PREFIX, recipe_approved
from teatree.core.models import blocked_step
from teatree.core.models.question_subject import HELD_SET_MARKER_PREFIX
from teatree.core.review import owner_waits
from teatree.core.worktree import stuck_pr_notice, survivor_notice
from teatree.core.worktree.unshipped_work import UNSHIPPED_WORK_PREFIX
from teatree.loop.scanners import triage_cards


def core_answer_readers() -> dict[str, AnswerReader]:
    coordinated = (
        decision_prefix(COORDINATOR_RUN),
        decision_prefix(AGENT_RUN),
        CRITICAL_WORKFLOW_PREFIX,
        WORK_REQUEST_MARKER,
        UNSHIPPED_WORK_PREFIX,
        INERT_GATE_PREFIX,
        REVIEW_HELD_PREFIX,
        REFUSAL_MARKER_PREFIX,
    )
    return {
        **dict.fromkeys(coordinated, OutsideWriteWindow(hand_decision_to_coordinator)),
        HELD_CALL_MARKER: OutsideWriteWindow(apply_held_call_answer),
        survivor_notice.MARKER_PREFIX: survivor_notice.stop_writers_on_answer,
        RECIPE_APPROVAL_PREFIX: ReadElsewhere(recipe_approved),
        owner_waits.LIVE_POST_MARKER_PREFIX: ReadElsewhere(owner_waits.ask_owner_to_approve_post),
        blocked_step.MARKER_PREFIX: ReadElsewhere(blocked_step.blocked),
        HELD_SET_MARKER_PREFIX: ReadElsewhere(held_review_card.admin_chose_to_ship),
        PARKED_MARKER_PREFIX: ReadElsewhere(parked_ticket_decision.apply_retire_answers),
        stuck_pr_notice.MARKER_PREFIX: ReadElsewhere(stuck_pr_notice.discharge_stopped),
        triage_cards.MARKER_PREFIX: ReadElsewhere(triage_cards.answered_signals),
    }
