"""Each assessed ``needs-triage`` issue becomes its own owner card, once the factory settled what it could.

The triage assessor's recommendations land as ``PendingTriageRecommendation`` rows. This
module acts on them:

* **Settle first.** A row whose issue the forge reports closed, or whose issue no longer carries
    ``needs-triage``, is settled with the reason recorded and raises no card. A card that the shared
    record-time settlement (``question_settlement.settle_at_record``) closes settles its row the same way.
* **Ask the rest, every one.** Every other PENDING row gets one owner card. There is no cap:
    the number of cards is kept low by the settling above, never by a limit.
* **Apply the answer.** An answered card becomes a ``triage_assessor.answered`` signal; the
    mechanical handler ``teatree.loop.mechanical_triage.apply_triage_answer`` does the forge
    write and stamps the row, so this scanner side never writes to a forge.
"""

import logging
from typing import TYPE_CHECKING

from teatree.config.repos_row import RemoteRepository, RepoAction, allows
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import NEEDS_TRIAGE_LABEL, DeferredQuestion, DeferredQuestionError, PendingTriageRecommendation
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.needs_triage_query import _issue_labels

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

logger = logging.getLogger(__name__)

MARKER_PREFIX = "triage-recommendation:"
ANSWERED_KIND = "triage_assessor.answered"

#: The option labels the applier acts on, matched verbatim.
CLOSE_IT = "Close it"
ASK_FOR_DETAILS = "Ask for details"
KEEP_IT_OPEN = "Keep it open"
LEAVE_IT = "Leave it as is"

_CLOSE = CardOption(CLOSE_IT, "I close the issue and record the reason in its description.")
_DETAILS = CardOption(ASK_FOR_DETAILS, "I add the needs-info label to the issue.")
_KEEP = CardOption(KEEP_IT_OPEN, "I leave the issue open and record your decision.")
_LEAVE = CardOption(LEAVE_IT, "I change nothing on the issue and record your decision.")

#: verdict -> (question, what the assessment recommends, recommended option, other option)
_VERDICT_CARDS: dict[str, tuple[str, str, CardOption, CardOption]] = {
    "close": ("Should I close this issue that waits for triage?", "closing it", _CLOSE, _LEAVE),
    "needs_info": (
        "Should I mark this issue that waits for triage as needing more details?",
        "asking for more details",
        _DETAILS,
        _LEAVE,
    ),
    "keep": ("Should this issue that waits for triage stay open?", "keeping it open", _KEEP, _CLOSE),
}


def marker(row: PendingTriageRecommendation) -> str:
    return f"{MARKER_PREFIX}{row.pk}"


def _pending(overlay: str) -> list[PendingTriageRecommendation]:
    return list(
        PendingTriageRecommendation.objects.filter(
            status=PendingTriageRecommendation.Status.PENDING, overlay=overlay
        ).order_by("pk")
    )


def settled_reason(host: "CodeHostBackend", row: PendingTriageRecommendation) -> str:
    """Why the factory needs no owner answer for *row*, or ``""`` when the owner must decide.

    A forge read that fails decides nothing: the card is raised, never skipped on a guess.
    """
    try:
        issue = host.get_issue(row.issue_url)
    except Exception:  # noqa: BLE001 — an unreadable issue is asked about, never settled on a guess
        logger.info("triage cards: could not read %s; asking the owner", row.issue_url)
        return ""
    if not isinstance(issue, dict) or "error" in issue:
        return ""
    state = issue.get("state")
    if isinstance(state, str) and state.lower() == "closed":
        return "the issue is already closed"
    labels = _issue_labels(issue)
    if NEEDS_TRIAGE_LABEL not in labels:
        return "the issue no longer waits for triage"
    return ""


def _link(row: PendingTriageRecommendation) -> str:
    title = " ".join(row.title.replace("|", " ").replace(">", " ").replace("<", " ").split())
    return f"<{row.issue_url}|{title or 'the issue'}>"


def card_for(row: PendingTriageRecommendation) -> tuple[str, QuestionCard]:
    question, recommends, recommended, other = _VERDICT_CARDS[row.verdict]
    from teatree.core.models.owner_card_subject import issue_subject

    card = QuestionCard(
        decision=AdminDecision.PRODUCT_SCOPE,
        checked=("The issue was open and waiting for triage when this card was raised.",),
        blocker="Only the owner decides what happens to an issue in the backlog.",
        why=f"The triage assessment recommends {recommends}, and nothing changes on the issue until you answer.",
        options=(CardOption(recommended.label, recommended.description, recommended=True), other),
        about=issue_subject(row.issue_url, row.title),
    )
    rationale = " ".join(row.rationale.split())
    for quote in (f"{_link(row)} {rationale}".strip(), _link(row), f"<{row.issue_url}|the issue>"):
        if not card.quote_problems(question, quote):
            return question, card.with_quote(question, quote)
    return question, card


def _record(row: PendingTriageRecommendation) -> None:
    from teatree.core.question_heal import record_withheld

    question, card = card_for(row)
    try:
        DeferredQuestion.record(question, dedupe_marker=marker(row), card=card)
    except DeferredQuestionError as exc:
        record_withheld(
            f"{question} {row.issue_url}", [str(exc)], parked_task=None, task_session=None, dedupe_marker=marker(row)
        )


def raise_cards(host: "CodeHostBackend", overlay: str) -> int:
    """Settle or card every PENDING recommendation of *overlay* that has no card yet; return how many were carded.

    A recommendation on an issue outside the ticket sweep's repositories waits uncarded and unread.
    """
    rows = _pending(overlay)
    asked = set(
        DeferredQuestion.objects.filter(dedupe_marker__in=[marker(row) for row in rows]).values_list(
            "dedupe_marker", flat=True
        )
    )
    carded = 0
    for row in rows:
        target = RemoteRepository.from_item_url(row.issue_url)
        swept = target is not None and allows(target.project, RepoAction.SWEEP_ISSUES, forge=target.forge)
        if marker(row) in asked or row.verdict not in _VERDICT_CARDS or not swept:
            continue
        try:
            if reason := settled_reason(host, row):
                row.reject(action_taken=f"Settled by the factory: {reason}.")
                continue
            _record(row)
            carded += 1
        except Exception:
            logger.exception("triage cards: could not card recommendation %s", row.pk)
    return carded


def answered_signals(overlay: str) -> list[ScanSignal]:
    """One ``triage_assessor.answered`` signal per owner-answered card; a card closed unanswered settles its row."""
    rows = {marker(row): row for row in _pending(overlay)}
    latest: dict[str, DeferredQuestion] = {}
    for question in DeferredQuestion.objects.filter(dedupe_marker__in=list(rows)).order_by("pk"):
        latest[question.dedupe_marker] = question
    signals: list[ScanSignal] = []
    for key, question in latest.items():
        row = rows[key]
        if question.dismissed_at is not None:
            reason = question.dismissed_reason.strip() or "no reason was given"
            row.reject(action_taken=f"Settled without an answer: {reason}.")
        elif question.answered_on_owner_channel:
            signals.append(
                ScanSignal(
                    kind=ANSWERED_KIND,
                    summary=f"Owner answered the triage card for {row.issue_url}: {question.answer_text.strip()}",
                    payload={
                        "recommendation_id": row.pk,
                        "question_id": question.pk,
                        "url": row.issue_url,
                        "overlay": overlay,
                    },
                )
            )
    return signals


__all__ = [
    "ANSWERED_KIND",
    "ASK_FOR_DETAILS",
    "CLOSE_IT",
    "KEEP_IT_OPEN",
    "LEAVE_IT",
    "MARKER_PREFIX",
    "answered_signals",
    "card_for",
    "marker",
    "raise_cards",
    "settled_reason",
]
