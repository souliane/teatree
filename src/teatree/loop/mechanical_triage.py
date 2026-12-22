"""Apply the owner's answer on a triage card to the issue, then stamp the recommendation.

The ``triage_assessor.answered`` signal names the recommendation and the answered card. The
chosen option decides the forge write: close with the reason in the description, add the
``needs-info`` label, or nothing. The row is approved when the owner picked the recommended
option and rejected otherwise; ``action_taken`` records what happened. A forge write that is
refused or fails leaves the row PENDING, so the next tick retries it; a close whose reason defers work
without an open obligation can never succeed as written, so it settles the row and tells the owner once.
"""

import logging
from typing import TYPE_CHECKING

from teatree.core.backend_protocols import IssueClose, IssueCloseReason
from teatree.core.issue_hygiene import DeferralRefusedError, IssueWriteConflictError, close_with_rationale, label_issue
from teatree.core.modelkit.card_option import Recommendation
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.question_card import match_action_option
from teatree.core.models import DeferredQuestion, PendingTriageRecommendation
from teatree.core.notify import NotifyKind, notify_user
from teatree.core.send_proxy import OutboundBlockedError
from teatree.loop.dispatch import ActionPayload
from teatree.loop.scanners.triage_cards import ASK_FOR_DETAILS, CLOSE_IT

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

logger = logging.getLogger(__name__)

NEEDS_INFO_LABEL = "needs-info"


def _host(payload: ActionPayload, issue_url: str) -> "CodeHostBackend | None":
    from teatree.backends.loader import get_code_host_for_url
    from teatree.core.overlay_loader import get_overlay

    return get_code_host_for_url(get_overlay(str(payload.get("overlay") or "") or None), issue_url)


def _close(host: "CodeHostBackend", row: PendingTriageRecommendation) -> str | None:
    rationale = row.rationale.strip() or "no rationale was recorded"
    try:
        outcome = close_with_rationale(
            host=host,
            issue_url=row.issue_url,
            close=IssueClose(
                f"Closed after the owner's triage decision: {rationale}",
                IssueCloseReason.NOT_PLANNED,
                action="triage_owner_close",
            ),
        )
    except DeferralRefusedError as refusal:
        notify_user(
            f"Your answer {CLOSE_IT!r} on the triage card was not applied. {refusal}",
            kind=NotifyKind.INFO,
            idempotency_key=f"triage-close-deferral-{row.pk}",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
        return f"Not closed: {refusal}"
    except (OutboundBlockedError, IssueWriteConflictError):
        logger.warning("apply_triage_answer: the close of %s was refused; it stays pending", row.issue_url)
        return None
    if outcome.kind == "external_refused":
        return "Not closed: someone else filed the issue."
    return "Closed the issue with the reason in its description."


def _forge_write(label: str, payload: ActionPayload, row: PendingTriageRecommendation) -> str | None:
    """What the chosen *label* did on the forge, or ``None`` when it could not be done this tick."""
    if label not in {CLOSE_IT, ASK_FOR_DETAILS}:
        return "Nothing changed on the issue."
    host = _host(payload, row.issue_url)
    if host is None:
        logger.info("apply_triage_answer: no code host resolved for %s", row.issue_url)
        return None
    if label == CLOSE_IT:
        return _close(host, row)
    try:
        label_issue(host=host, issue_url=row.issue_url, add=(NEEDS_INFO_LABEL,), action="triage_owner_label")
    except (OutboundBlockedError, IssueWriteConflictError):
        logger.warning("apply_triage_answer: the label on %s was refused; it stays pending", row.issue_url)
        return None
    return f"Added the {NEEDS_INFO_LABEL} label."


def apply_triage_answer(payload: ActionPayload) -> None:
    row = PendingTriageRecommendation.objects.filter(
        pk=payload.get("recommendation_id"), status=PendingTriageRecommendation.Status.PENDING
    ).first()
    question = DeferredQuestion.objects.filter(pk=payload.get("question_id")).first()
    if row is None or question is None:
        return
    answer = question.answer_text.strip()
    option = match_action_option(question.options_json, answer)
    if option is None:
        row.reject(action_taken=f"Nothing changed on the issue; the owner answered: {answer}")
        return
    done = _forge_write(option.label, payload, row)
    if done is None:
        return
    summary = f"Owner chose {option.label!r}. {done}"
    if Recommendation.of(question.options_json).picks(option):
        row.approve(action_taken=summary)
    else:
        row.reject(action_taken=summary)


__all__ = ["NEEDS_INFO_LABEL", "apply_triage_answer"]
