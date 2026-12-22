"""The card an e2e run raises to have its browser check waived once, and what an admin's yes to it records."""

import logging
from typing import Final

from teatree.core.gates.e2e_waiver import CARD_PREFIX, bound_waiver, read_waiver_head, record_e2e_waiver, waiver_marker
from teatree.core.modelkit.answer_text import option_label
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestion

#: The one option label that waives; the sandbox hint for `ticket e2e-bypass` names it.
WAIVE_ONCE: Final = "Approve skipping it once"
logger = logging.getLogger(__name__)

__all__ = ["CARD_PREFIX", "WAIVE_ONCE", "apply_answer_row", "bound_waiver", "read_answer_git", "waiver_marker"]


def apply_answer_row(row: DeferredQuestion) -> bool:
    """Record the bypass at the card's commit for the admin who chose the waiver; any other answer records nothing."""
    if not row.answered_by_an_admin or option_label(row.answer_text).casefold() != WAIVE_ONCE.casefold():
        return True
    if not (approver := acting_admin_for(row)):
        return False
    if (bound := bound_waiver(row)) is None:
        logger.warning("Waiver card %s is not bound to its own ticket and commit, so no bypass is recorded", row.pk)
        return True
    ticket, head = bound
    reason = f"{approver} waived the browser check once at {head[:12]} on card {row.pk}"
    return record_e2e_waiver(ticket, head, approver=approver, reason=reason) is not None


def read_answer_git(row: DeferredQuestion) -> None:
    if (bound := bound_waiver(row)) is not None:
        read_waiver_head(*bound)
