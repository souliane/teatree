"""A tap on a card's option button: the card it answers, the checks a typed answer meets, a line when it cannot count.

The tap answers the card its buttons belong to: the card itself, or the card a copy of its buttons shows, such as the
preview Slack draws under a reminder's link. A tap that answers nothing, or an answer the active preset keeps from
starting, gets one line saying so, never silence.
"""

import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from teatree.core import notify_targets
from teatree.core.admission.dispatch_mask import headless_admission_block_reason
from teatree.core.intake import ticket_start_approval
from teatree.core.managers_task_claim import claim_admission_block_reason
from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_types import NotifyOptions
from teatree.core.owner_dm.card_send import reply_in_card_thread
from teatree.core.owner_question_message import ALREADY_ANSWERED, NO_LONGER_NEEDED, closed_message, replace_root
from teatree.loop.owner_identity import asker_level, configured_owner_id, is_the_owner
from teatree.loop.question_binding import apply_bound_answer, is_question_addressee
from teatree.loop.question_binding_outcomes import BoundAnswer, TypedIn
from teatree.loop.question_tap import Tap, parse_tap, tapped_label
from teatree.types import AskerLevel
from teatree.utils.overlay_reader import all_overlays

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

#: The signal of every line a tap gets back; an hour in its key keeps a person's repeated taps to one line an hour.
TAP_REPLY_SIGNAL = "card-tap-reply"
NO_CARD_LINE = (
    "That button belongs to no card that waits for an answer, so nothing was recorded. "
    "Tap the option on the card itself: the reminder links each card that waits."
)
logger = logging.getLogger(__name__)


def answer_from_click(
    payload: dict,
    *,
    backend: "MessagingBackend",
    on_answer: Callable[[DeferredQuestion], object] | None = None,
) -> bool:
    """Record the addressee's tapped option and close the card; ``True`` only when this tap answered it."""
    owner_id = configured_owner_id(backend)
    seen = partial(_click_outcome, owner_id=owner_id, tap=None)

    try:
        tap = parse_tap(payload)
    except (AttributeError, TypeError, ValueError):
        seen("malformed")
        return False
    if tap is None:
        seen("not-an-option")
        return False
    return _answer_tap(tap, backend=backend, on_answer=on_answer, owner_id=owner_id)


def _answer_tap(
    tap: Tap,
    *,
    backend: "MessagingBackend",
    on_answer: Callable[[DeferredQuestion], object] | None,
    owner_id: str,
) -> bool:
    seen = partial(_click_outcome, owner_id=owner_id, tap=tap)
    channel, message_ids = tap.card_keys()
    question = (
        DeferredQuestion.objects.filter(
            slack_channel=channel,
            slack_ts__in=message_ids,
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        )
        .order_by("-slack_ts")
        .first()
    )
    if question is None:
        seen("no-question")
        _tell_the_tapper(tap, backend, NO_CARD_LINE, about="no-card", owner_id=owner_id)
        return False
    try:
        addressee = is_question_addressee(question, tap.user_id, backend)
    except Exception:
        logger.debug("The identity lookup for a tap failed", exc_info=True)
        seen("identity-unavailable", question.pk)
        return False
    if not addressee:
        seen("not-the-owner" if owner_id else "no-owner-id")
        return False
    if question.is_pending:
        label = tapped_label(question, tap)
        if label is None:
            seen("option-gone", question.pk)
            return False

        def recorded(applied: DeferredQuestion) -> None:
            seen("recorded", applied.pk)
            if on_answer is not None:
                on_answer(applied)

        if apply_bound_answer(
            BoundAnswer(
                question=question, answer=label, answered_by=tap.user_id, from_click=True, typed_in=TypedIn.CHAT
            ),
            backend=backend,
            on_answer=recorded,
        ):
            question.refresh_from_db()
            _say_when_held(question)
            return True
        question.refresh_from_db()
    if not question.is_pending:
        seen("already-closed", question.pk)
        _show_closed(question, tap, backend, owner_id=owner_id)
    return False


def _show_closed(question: DeferredQuestion, tap: Tap, backend: "MessagingBackend", *, owner_id: str) -> None:
    """Edit the closed card to say so; a tap on a copy also gets the line, since the edit is not where it tapped."""
    closing = NO_LONGER_NEEDED if question.dismissed_at else f"{ALREADY_ANSWERED}{question.answer_text}"
    replace_root(question, closed_message(question, closing), backend)
    if tap.copied_from is not None:
        _tell_the_tapper(tap, backend, closing, about=f"closed:{question.pk}", owner_id=owner_id)


def _tell_the_tapper(tap: Tap, backend: "MessagingBackend", line: str, *, about: str, owner_id: str) -> None:
    """One line to an admin whose tap changed nothing they can see; never raises, so the tap's outcome stands."""
    try:
        if not (is_the_owner(tap.user_id, owner_id) or asker_level(tap.user_id, backend) is AskerLevel.ADMIN):
            return
        in_card_channel = bool(tap.channel) and tap.channel == notify_targets.admin_card_channel()
        notify_user_outcome(
            line,
            kind=NotifyKind.INFO,
            idempotency_key=f"{TAP_REPLY_SIGNAL}:{about}:{tap.user_id}:{timezone.now():%Y-%m-%dT%H}",
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(
                backend=backend,
                user_id=None if in_card_channel else tap.user_id,
                thread_ts=tap.root_ts if in_card_channel else "",
                factory_wide=in_card_channel,
                linkify=False,
            ),
        )
    except Exception:
        logger.warning("Could not tell the admin why a tap changed nothing", exc_info=True)


def _say_when_held(question: DeferredQuestion) -> None:
    """Say in the card's thread, once, why the recorded answer starts no work now; nothing when work can start."""
    try:
        refused = headless_admission_block_reason() if _starts_ticket_work(question) else ""
        if not refused:
            return
        why = claim_admission_block_reason() or _preset_runs_no_ticket_work()
        line = f"I recorded {question.answer_text}, but nothing starts on it now: {why}. It starts once that changes."
        reply_in_card_thread(question, line, key=f"{TAP_REPLY_SIGNAL}:held:{question.stable_notify_ref}")
    except Exception:
        logger.warning("Could not say why the answer to card %s starts no work now", question.pk, exc_info=True)


def _preset_runs_no_ticket_work() -> str:
    return f"the active preset {resolve_active_mode().name} runs no ticket work"


def _starts_ticket_work(question: DeferredQuestion) -> bool:
    """Whether the recorded answer starts work on a ticket, as the card kind's own reader reads the answer."""
    if ticket_start_approval.Verb.answered_yes(question):
        return True
    readers = (overlay.answer_starts_ticket_work for overlay in all_overlays().values())
    read = next(filter(None, readers), None)
    return bool(read is not None and read(question))


def _click_outcome(outcome: str, question_pk: int | None = None, *, owner_id: str, tap: Tap | None) -> None:
    try:
        identities = (overlay.owner_identity for overlay in all_overlays().values())
        identity = next((hook for hook in identities if hook is not None), None)
    except ImproperlyConfigured:
        identity = None
    root_ts, user_id = (tap.root_ts, tap.user_id) if tap else ("", "")
    if identity is not None:
        identity.log_tap(outcome, owner_id, root_ts, user_id, question_pk)
    elif outcome in {"no-owner-id", "not-the-owner"}:
        logger.warning("Refused a tap on the card at message %s: not the owner or ticket addressee", root_ts)
    elif outcome in {"malformed", "identity-unavailable"}:
        logger.warning("Refused a tap: %s", outcome)


__all__ = ["NO_CARD_LINE", "TAP_REPLY_SIGNAL", "answer_from_click"]
