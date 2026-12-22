"""Which queued question a Slack reply answers — one binder, both consumers.

Two independent consumers drain the same ``PendingChatInjection.loop_unreplied()``
queue: the tick-cadence ``AskUserQuestionReplyScanner`` and the event-driven
``run_slack_answer_cycle`` (an inbound-event wake, ~1s). The cycle wins nearly every
race. Both consumers bind through this module, so the reply→question join cannot drift
between them.

The ladder, strongest evidence first:

(a) an explicit ``#<id>`` prefix — a direct question reference in an owner reply — naming a
question mirrored on the reply's own DM;
(b) the reply's ``thread_ts`` — in a ticket root, the newest recorded post before
the reply must name a pending card; in an older card thread, two candidate cards
bind NOTHING and the owner is asked to choose with ``#<id>``;
(c) a top-level reply when exactly ONE live question is mirrored on the channel.

More than one candidate and no thread or id binds NOTHING. Picking the newest
pending one would silently answer the wrong row.

Every rung binds only a reply whose recorded author is the question's Slack
addressee: the ticket requester when linked, otherwise the configured owner.

A tap on an option button is the strongest evidence of all; :mod:`teatree.loop.question_click` joins it onto its
card and applies it through :func:`apply_bound_answer`. Every applied answer, typed or tapped, closes the card in place.
"""

import logging
import re
from collections.abc import Callable, Iterable
from functools import partial
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from teatree.core import notify_targets
from teatree.core.answering.appliers import apply_answered
from teatree.core.answering.card_authority import answer_provenance, card_answer_refusal
from teatree.core.models import PendingChatInjection, TicketDmPost, TicketDmThread
from teatree.core.models.acting_admin import record_acting_admin
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.operator_identity import verified_identity
from teatree.core.models.owner_intervention import OwnerIntervention
from teatree.core.models.question_actions import is_action_question
from teatree.core.models.question_text import (
    BUTTON_ANSWER_NOTE,
    DIRECT_OPTION_ANSWER_NOTE,
    OPTION_NUMBER_RE,
    PUSH_GATES_PREFIX,
    PUSH_WITHOUT_CHECKS,
    addressed_question,
    exact_label,
    live_options,
    option_labels,
    picked_answer,
    recorded_options,
)
from teatree.core.notify_targets import question_addressee
from teatree.core.owner_dm.card_send import reply_in_card_thread
from teatree.core.owner_question_message import answered_line, closed_message, replace_root
from teatree.loop.inbound_reading import InboundIntent, InboundReader
from teatree.loop.owner_grant_recorder import AnswerGrants, holds_card_open
from teatree.loop.owner_identity import asker_level, configured_owner_id, is_the_owner
from teatree.loop.question_binding_outcomes import (
    CLOSED_CARD_STOPS,
    AmbiguousCards,
    BoundAnswer,
    CardThreadStop,
    TypedIn,
    UnmatchedCardThread,
    taken_as_answer_line,
)
from teatree.types import AskerLevel
from teatree.utils.overlay_reader import all_overlays

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

_EXPLICIT_ANSWER_RE = re.compile(r"^\s*answer:\s*(\S(?:.*\S)?)\s*$", re.IGNORECASE | re.DOTALL)
_READS_AS_QUESTION = "the text reads as a question"
logger = logging.getLogger(__name__)


def is_question_addressee(question: DeferredQuestion, user_id: str, backend: "MessagingBackend") -> bool:
    if not user_id:
        return False
    owner_id = configured_owner_id(backend)
    level = asker_level(user_id, backend)
    if level is not AskerLevel.ADMIN and not is_the_owner(user_id, owner_id):
        return level is not AskerLevel.UNKNOWN and not card_answer_refusal(
            question, f"slack:{user_id}", admin=False, owner_id=owner_id
        )
    if user_id == question_addressee(question, owner_id=owner_id).user_id:
        return True
    if not question.slack_channel or not question.slack_ts:
        return False
    return question.slack_channel in {notify_targets.admin_card_channel(), backend.open_dm(user_id)}


def bind_reply(
    reply: PendingChatInjection,
    *,
    reader: InboundReader,
    backend: "MessagingBackend",
    text: str = "",
    quiet: bool = False,
) -> BoundAnswer | AmbiguousCards | UnmatchedCardThread | None:
    """The question *reply* answers and the answer to apply, or ``None``.

    *text* overrides the row body for a caller that coalesces several rows into
    one logical turn. *quiet* is for a caller binding a reply a consumer already logged the outcome of.
    See the module docstring for the binding ladder.
    """
    note = partial(_log_reply, reply, quiet=quiet)
    owner_reply = is_the_owner(reply.user_id, configured_owner_id(backend))
    body = text or reply.text
    addressed = addressed_question(body)
    if addressed is not None:
        question_id, body = addressed
        question = _pending_by_id(question_id, channel=reply.channel)
        key = "id"
        if (
            question is None
            and cards_in_thread(
                channel=reply.channel, thread_ts=reply.thread_ts, before_ts=reply.slack_ts, backend=backend
            )[0]
        ):
            stop = _closed_stop(
                DeferredQuestion.objects.filter(pk=question_id, slack_channel=reply.channel),
                otherwise=UnmatchedCardThread(CardThreadStop.NOT_WAITING, question_id),
            )
            note(f"ignored: {stop.reason}")
            return stop if owner_reply else None
    else:
        inferred = _inferred_cards(reply, backend=backend, body=body, reader=reader)
        if isinstance(inferred, AmbiguousCards):
            note(f"ambiguous: questions {inferred.question_ids} share this thread")
            return inferred if owner_reply else None
        if isinstance(inferred, UnmatchedCardThread):
            note(f"ignored: {inferred.reason}")
            return inferred if owner_reply else None
        question, key = inferred
    addressee = False
    if question is not None:
        try:
            addressee = is_question_addressee(question, reply.user_id, backend)
        except Exception:
            note("deferred: the addressee check failed")
            raise
    if question is None or not addressee:
        if question is None:
            no_card = "no pending card in this thread" if reply.thread_ts else "no pending card"
            note(f"ignored: {key or no_card}")
        else:
            note("rejected: author is not the addressee")
        return None
    resolve = partial(resolve_answer, reader=reader, in_words=bool(reply.thread_ts) or owner_reply)
    bound = _bind_found(reply, question=question, body=body, resolve=resolve, note=note)
    if isinstance(bound, BoundAnswer):
        note(f"bound question {question.pk}", key=key)
    return bound if key != "ticket-behind" or isinstance(bound, BoundAnswer) else None


def _overlay_answer_in_words() -> Callable[..., str | None] | None:
    try:
        hooks = (overlay.answer_in_words for overlay in all_overlays().values())
        return next((hook for hook in hooks if hook is not None), None)
    except ImproperlyConfigured:
        return None


def _is_push_gate_waiver(question: DeferredQuestion, answer: str) -> bool:
    return question.dedupe_marker.startswith(PUSH_GATES_PREFIX) and (
        picked_answer((PUSH_WITHOUT_CHECKS,), answer) is not None
    )


def _bind_found(
    reply: PendingChatInjection,
    *,
    question: DeferredQuestion,
    body: str,
    resolve: Callable[[str, DeferredQuestion], str | None],
    note: partial[None],
) -> BoundAnswer | UnmatchedCardThread | None:
    if is_action_question(question):
        note("action-card discussion requested")
        return UnmatchedCardThread(CardThreadStop.OPTIONS_ONLY, question.pk) if reply.thread_ts else None
    answer = resolve(body, question)
    waiver = answer is not None and _is_push_gate_waiver(question, answer)
    if waiver and OPTION_NUMBER_RE.fullmatch(body) is None and not _is_push_gate_waiver(question, body):
        answer = None
    if answer is not None and reply.thread_ts and _offers_options(question):
        answer = picked_answer(option_labels(question.options_json), answer)
    if answer is None:
        if reply.thread_ts and question.audience == DeferredQuestion.Audience.ADMIN_QUESTION:
            note("card discussion requested")
            labels = tuple(option_labels(question.options_json))
            return UnmatchedCardThread(CardThreadStop.OPTIONS_ONLY, question.pk, labels)
        note(f"ignored: {_READS_AS_QUESTION}")
        return None
    return BoundAnswer(
        question=question,
        answer=answer,
        answered_by=reply.user_id,
        outside_the_thread=not reply.thread_ts,
        direct_option=waiver,
        typed_in=TypedIn.CHAT,
    )


def _offers_options(question: DeferredQuestion) -> bool:
    return question.audience == DeferredQuestion.Audience.ADMIN_QUESTION and bool(
        recorded_options(question.options_json)
    )


def _log_reply(reply: PendingChatInjection, decision: str, *, key: str = "", quiet: bool = False) -> None:
    if quiet:
        return
    logger.info(
        "slack reply %s in %s thread %s: %s%s",
        reply.slack_ts,
        reply.channel,
        reply.thread_ts,
        decision,
        f" key={key}" if key else "",
    )


def log_coalesced_replies(
    rows: list[PendingChatInjection], result: BoundAnswer | AmbiguousCards | UnmatchedCardThread | None
) -> None:
    if isinstance(result, BoundAnswer):
        decision = f"bound question {result.question.pk} as part of a coalesced turn"
    elif isinstance(result, AmbiguousCards):
        decision = f"ambiguous: questions {result.question_ids} share this thread"
    elif isinstance(result, UnmatchedCardThread):
        decision = f"rejected: {result.reason}"
    else:
        decision = "ignored: this coalesced turn did not select a card"
    for row in rows[1:]:
        _log_reply(row, decision)


def apply_bound_answer(
    bound: BoundAnswer,
    *,
    backend: "MessagingBackend | None" = None,
    on_answer: Callable[[DeferredQuestion], object] | None = None,
    resume_task: bool = True,
) -> bool:
    """Resolve the bound question and close its posted card; optionally resume its parked task.

    ``False`` means a concurrent answer won the single-use CAS, which the caller
    treats as "this reply resolved nothing" and rolls its own claim back.
    """
    if (is_action_question(bound.question) and not bound.from_click) or holds_card_open(bound, backend):
        return False
    named_on_slack = bound.via == DeferredQuestion.ResolvedVia.SLACK and bool(bound.answered_by)
    admin = (
        not named_on_slack
        or is_the_owner(bound.answered_by, configured_owner_id(backend))
        or asker_level(bound.answered_by, backend) is AskerLevel.ADMIN
    )
    via = answer_provenance(bound.via, admin=admin)
    resolver = (
        f"{via}:{bound.answered_by}" if via == bound.via else f"{via}:{bound.verified_person or bound.answered_by}"
    )
    reply_note = DIRECT_OPTION_ANSWER_NOTE if bound.direct_option else ""
    with transaction.atomic():
        applied = bound.question.apply_answer(bound.answer, resolved_via=via)
        if applied is not None:
            # No identity is fabricated for an unknown answered_by — the identity half of
            # resolver_id stays empty, but the audit row itself is never skipped.
            with verified_identity(bound.verified_person):
                DeferredQuestionAudit.objects.create(
                    question=applied,
                    action="answered",
                    answer_text=applied.answer_text,
                    resolver_id=resolver,
                    note=BUTTON_ANSWER_NOTE if bound.from_click else reply_note,
                )
                AnswerGrants.note_none(applied, bound)
            record_acting_admin(applied)
            OwnerIntervention.objects.note(applied)
        if applied is not None and resume_task:
            from teatree.core.models import answer_resumes, task_handoff

            task_handoff.resume_on_answer(applied, answer_resumes.task_resumed_as_the_answer_lands(applied))
    if applied is None:
        return False
    if on_answer is not None:
        on_answer(applied)
    apply_answered(question_ids=(applied.pk,))
    if backend is not None and applied.audience == DeferredQuestion.Audience.ADMIN_QUESTION:
        replace_root(applied, closed_message(applied, answered_line(applied)), backend)
        if bound.outside_the_thread and not bound.from_click:
            reply_in_card_thread(
                applied,
                taken_as_answer_line(bound),
                key=f"taken-as-answer:{applied.pk}",
                backend=backend,
                user_id=bound.answered_by or None,
            )
    return True


def _owner_free_text_answer(text: str) -> str | None:
    explicit = _EXPLICIT_ANSWER_RE.match(text)
    if explicit is not None:
        return explicit.group(1)
    return text if text.strip().casefold() in {"yes", "no", "approve", "decline"} else None


def resolve_answer(
    text: str, question: DeferredQuestion, *, reader: InboundReader, in_words: bool = False
) -> str | None:
    """Map a reply body to the answer to apply, or ``None`` when it is not one.

    A digit ``N`` requires the question's ``options_hash`` to still match the
    live option set: a mismatch returns ``None`` (stale — no wrong-label
    application) so the reply is left for the ordinary DM path; a matching hash
    with ``N`` in range maps to ``options[N-1].label``. An out-of-range digit
    is applied as typed only for non-owner questions without recorded options.

    A non-digit body on other questions is READ first, because a message that is itself a QUESTION must not be
    consumed as the answer to the pending one: an interrogative one returns ``None`` and is left to the reactive
    cycle, which answers it or dispatches it. An overlay's ``answer_in_words`` hook maps a non-digit body onto the
    live options; without one, owner option cards accept only recorded labels without a model read. An optionless
    owner card takes ``Answer:`` or a short decision word; with *in_words* (a reply in its thread, or the owner's
    own reply anywhere) the overlay reads the reply as plain words, so the owner never needs a form. The asymmetry
    is deliberate — mistaking a question for an answer destroys the question, while mistaking an answer for a
    question costs one extra round trip.
    """
    if not text.strip() or is_action_question(question):
        return None
    if question.audience == DeferredQuestion.Audience.ADMIN_QUESTION and not recorded_options(question.options_json):
        typed = _owner_free_text_answer(text)
        reading = _overlay_answer_in_words() if typed is None and in_words else None
        return typed if reading is None else reading(text, question, reader=reader, live_options=None)
    match = OPTION_NUMBER_RE.match(text)
    if match is None:
        return _word_answer(text, question, reader=reader)
    options = live_options(question.options_json, question.options_hash)
    if options is None:
        return None
    index = int(match.group(1))
    answer = str(options[index - 1].get("label", "")) or text if 1 <= index <= len(options) else text
    labels = option_labels(question.options_json)
    owner_card = question.audience == DeferredQuestion.Audience.ADMIN_QUESTION
    return None if owner_card and labels and answer not in labels else answer


def _word_answer(text: str, question: DeferredQuestion, *, reader: InboundReader) -> str | None:
    in_words = _overlay_answer_in_words()
    if in_words is not None:
        return in_words(
            text, question, reader=reader, live_options=live_options(question.options_json, question.options_hash)
        )
    if (label := exact_label(option_labels(question.options_json), text)) is not None:
        return label
    if _offers_options(question):
        return None
    return None if reader(text).intent is InboundIntent.QUESTION else text


def _pending_by_id(question_id: int, *, channel: str) -> DeferredQuestion | None:
    return DeferredQuestion.objects.filter(
        pk=question_id,
        slack_channel=channel,
        answered_at__isnull=True,
        dismissed_at__isnull=True,
    ).first()


def _inferred_cards(
    reply: PendingChatInjection, *, backend: "MessagingBackend", body: str, reader: InboundReader
) -> tuple[DeferredQuestion | None, str] | AmbiguousCards | UnmatchedCardThread:
    if not reply.thread_ts:
        return DeferredQuestion.sole_for_reply(channel=reply.channel, after_ts=reply.slack_ts), "sole"
    return _thread_cards(reply, backend=backend, body=body, reader=reader)


def cards_in_thread(
    *, channel: str, thread_ts: str, before_ts: str, backend: "MessagingBackend"
) -> tuple[list[DeferredQuestion], str]:
    """Every card, pending or closed, whose own ts belongs to the reply's thread, and the key that matched."""
    posted = list(DeferredQuestion.posted_since(channel=channel, root_ts=thread_ts, before_ts=before_ts))
    if len(posted) == 1 and posted[0].slack_ts == thread_ts:
        return posted, "root"
    if not posted:
        return [], ""
    messages = backend.fetch_thread_replies(channel=channel, thread_ts=thread_ts)
    members = {thread_ts, *(str(message.get("ts", "")) for message in messages)}
    return [card for card in posted if card.slack_ts in members], "thread-member"


def _ticket_thread_card(
    reply: PendingChatInjection, ticket_thread: TicketDmThread, body: str
) -> tuple[DeferredQuestion | None, str] | UnmatchedCardThread:
    """The newest pending card of the ticket thread before *reply*, walking past posts that carry no card."""
    posts = (
        TicketDmPost.objects.filter(
            thread=ticket_thread, generation=ticket_thread.generation, slack_ts__lt=reply.slack_ts
        )
        .order_by("-slack_ts", "-pk")
        .select_related("question")
    )
    for index, post in enumerate(posts):
        question = post.question
        if question is None:
            continue
        if question.is_pending:
            return question, "ticket-newest" if index == 0 else "ticket-behind"
        if exact_label(option_labels(question.options_json), body) is not None:
            return UnmatchedCardThread(CardThreadStop.NOT_WAITING, question.pk)
        break
    return None, ""


def _thread_cards(
    reply: PendingChatInjection, *, backend: "MessagingBackend", body: str, reader: InboundReader
) -> tuple[DeferredQuestion | None, str] | AmbiguousCards | UnmatchedCardThread:
    ticket_thread = TicketDmThread.objects.filter(channel=reply.channel, root_ts=reply.thread_ts).first()
    if ticket_thread is not None:
        return _ticket_thread_card(reply, ticket_thread, body)
    return _ordinary_thread_cards(reply, backend=backend, body=body, reader=reader)


def could_be_about_a_card(reply: PendingChatInjection) -> bool:
    """Whether *reply* may be about a card, open or closed: it names one, sits in a card's thread or is the sole reply.

    Database only, so it reads no Slack thread: a card posted after the thread's root counts, and the card path
    decides the exact membership and says so when the card is already closed. A claim a crashed cycle left on a
    card answer counts too, so the card path retries its receipt.
    """
    if (
        reply.answer_kind == PendingChatInjection.AnswerKind.QUESTION_REPLY
        or addressed_question(reply.text) is not None
    ):
        return True
    if not reply.thread_ts:
        return DeferredQuestion.sole_for_reply(channel=reply.channel, after_ts=reply.slack_ts) is not None
    ticket_thread = TicketDmThread.objects.filter(channel=reply.channel, root_ts=reply.thread_ts).first()
    if ticket_thread is not None:
        return _ticket_thread_card(reply, ticket_thread, reply.text) != (None, "")
    posted = DeferredQuestion.posted_since(channel=reply.channel, root_ts=reply.thread_ts, before_ts=reply.slack_ts)
    return bool(list(posted))


def _ordinary_thread_cards(
    reply: PendingChatInjection, *, backend: "MessagingBackend", body: str, reader: InboundReader
) -> tuple[DeferredQuestion | None, str] | AmbiguousCards | UnmatchedCardThread:
    matched, key = cards_in_thread(
        channel=reply.channel, thread_ts=reply.thread_ts, before_ts=reply.slack_ts, backend=backend
    )
    all_pending = [card for card in matched if card.is_pending]
    pending = [card for card in all_pending if not is_action_question(card)]
    if len(all_pending) > 1:
        if not pending:
            return AmbiguousCards(tuple(card.pk for card in all_pending))
        if resolve_answer(body, pending[0], reader=reader) is None:
            return None, _READS_AS_QUESTION
        if len(pending) > 1:
            return AmbiguousCards(tuple(card.pk for card in pending))
    if pending:
        return pending[0], key
    if len(all_pending) == 1:
        return UnmatchedCardThread(CardThreadStop.OPTIONS_ONLY, all_pending[0].pk)
    return (
        _closed_stop(matched, otherwise=UnmatchedCardThread(CardThreadStop.CLOSED, matched[-1].pk))
        if matched
        else (None, "")
    )


def _closed_stop(cards: Iterable[DeferredQuestion], *, otherwise: UnmatchedCardThread) -> UnmatchedCardThread:
    """The stop for closed *cards*: the newest one withdrawn with no answer still owes the owner's words a reader."""
    withdrawn = [card.pk for card in cards if card.status == DeferredQuestion.STATUS_DISMISSED]
    return UnmatchedCardThread(CardThreadStop.WITHDRAWN, withdrawn[-1]) if withdrawn else otherwise


__all__ = [
    "CLOSED_CARD_STOPS",
    "AmbiguousCards",
    "BoundAnswer",
    "CardThreadStop",
    "UnmatchedCardThread",
    "apply_bound_answer",
    "bind_reply",
    "cards_in_thread",
    "configured_owner_id",
    "could_be_about_a_card",
    "log_coalesced_replies",
    "resolve_answer",
]
