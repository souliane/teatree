"""The refusals of a review request that a later pass lifts by itself: each waits quietly, and nobody is asked."""

from typing import Final

from teatree.core.gates.review_request_batch_gate import REFUSAL_REASON as WORK_GROUP_NOT_READY
from teatree.core.gates.review_request_draft_gate import DRAFT_REFUSALS
from teatree.core.gates.review_request_guard import (
    ALREADY_CLAIMED,
    ALREADY_POSTED,
    AUTHORSHIP_UNREADABLE,
    READ_FAILED_FAILSAFE,
)
from teatree.core.review.mr_state_question import AWAITING_COLD_REVIEW
from teatree.core.review.own_review_hold import (
    HEAD_MOVED,
    HEAD_UNREADABLE,
    HOLD_NOTE_STANDS,
    OWN_REVIEW_HOLDS,
    OWN_TEXT_UNREADABLE,
    OWN_TEXT_UNREPAIRED,
    TICKET_NOT_REVIEWED,
)

#: The factory's own review of the head is not clean yet, or its own text is being put right: that runs first.
OWN_WORK_WAITS: Final = frozenset(
    {OWN_REVIEW_HOLDS, AWAITING_COLD_REVIEW, TICKET_NOT_REVIEWED, HOLD_NOTE_STANDS, OWN_TEXT_UNREPAIRED}
)
#: Every refusal retried on a later pass without a card: the factory's own work, a person's own hold, an unread state.
QUIET_WAITS: Final = (
    OWN_WORK_WAITS
    | DRAFT_REFUSALS
    | {
        WORK_GROUP_NOT_READY,
        HEAD_UNREADABLE,
        HEAD_MOVED,
        OWN_TEXT_UNREADABLE,
        READ_FAILED_FAILSAFE,
        ALREADY_CLAIMED,
        ALREADY_POSTED,
        AUTHORSHIP_UNREADABLE,
    }
)
