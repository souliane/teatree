"""Turn the verified owner's words into owner grants; a message from anyone else records nothing."""

import hashlib
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from django.db import transaction
from django.utils import timezone

from teatree.agents.decision import Kind
from teatree.agents.judge import observe
from teatree.agents.rule_questions import merge_order_view, on_behalf_act, on_behalf_view
from teatree.core.issue_writes.note_authority import ISSUE_NOTE_GATE, note_grant
from teatree.core.modelkit.merge_order import merge_order
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.core.owner_dm.dashboard_channel import on_dashboard, sender_level
from teatree.core.owner_grant_source import LISTENER_PREFIX, slack_source
from teatree.hooks.gate_escape import ORDERED_TEXT_GATE, PRODUCT_APPROVAL_GATE, REPLACE_BRANCH_GATE
from teatree.loop.owner_identity import configured_owner_id, is_the_owner
from teatree.loop.question_binding_outcomes import BoundAnswer, TypedIn
from teatree.types import AskerLevel, ts_seconds

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.core.notify_types import NotifyOutcome

logger = logging.getLogger(__name__)

GRANT_GAP = "grant_gap"
NO_GRANT = "no_grant"
#: Where a person types words themselves; an answer typed through a tool or command settles a card and grants nothing.
_TYPED_BY_THE_PERSON = frozenset({TypedIn.CHAT, TypedIn.INBOX_FORM})
_ORDER_OPENING = re.compile(
    r"^\W*(yes|yep|yeah|ok|okay|approved?|confirmed?|go ahead|do it|ship it|merge it|proceed|i order)\b", re.IGNORECASE
)
_REFUSAL_OR_DOUBT = re.compile(r"\b(no|not|never|don'?t|stop|cancel|declined?|hold|wait|but)\b|\?", re.IGNORECASE)
#: The check each writer makes before it acts, so a grant is read back through the very lookup the writer calls.
_WRITER_CHECKS: Mapping[str, Callable[[str], OwnerGrant | None]] = {
    ISSUE_NOTE_GATE: note_grant,
    PRODUCT_APPROVAL_GATE: lambda url: OwnerGrant.objects.naming(PRODUCT_APPROVAL_GATE, url),
    REPLACE_BRANCH_GATE: lambda url: OwnerGrant.objects.naming(REPLACE_BRANCH_GATE, url),
}


@dataclass(frozen=True, slots=True)
class _Witness:
    recorded_by: str
    source: str
    said_at: datetime

    @classmethod
    def in_chat(cls, user: str, channel: str, ts: str) -> "_Witness":
        said_at = datetime.fromtimestamp(ts_seconds(ts, strict=True), tz=UTC)
        return cls(f"{LISTENER_PREFIX}{user}", slack_source(channel, ts), said_at)

    @classmethod
    def of_message(cls, message: "OwnerMessage") -> "_Witness":
        """A chat message is witnessed by its post; a dashboard message by its row, as the signed-in person wrote it."""
        chat = cls.in_chat(message.user, message.channel, message.ts)
        if not on_dashboard(message.channel):
            return chat
        return cls(message.user, f"{message.channel}:{message.ts}", chat.said_at)

    @classmethod
    def of_answer(cls, bound: BoundAnswer) -> "_Witness":
        """A chat answer is witnessed by its posted card; an inbox answer by the signed-in person's answer to it."""
        question = bound.question
        if bound.typed_in is TypedIn.CHAT and question.slack_channel and question.slack_ts:
            return cls.in_chat(bound.answered_by, question.slack_channel, question.slack_ts)
        return cls(bound.verified_person, f"question:{question.pk}", timezone.now())


@dataclass(frozen=True, slots=True)
class OwnerMessage:
    user: str
    channel: str
    ts: str
    thread_ts: str
    text: str


def _is_an_order(text: str) -> bool:
    return _ORDER_OPENING.match(text) is not None and _REFUSAL_OR_DOUBT.search(text) is None


def _record(*, quote: str, witness: _Witness, scope: GrantScope | None) -> OwnerGrant | None:
    if scope is None or not scope.subject or not quote.strip():
        return None
    same_order = OwnerGrant.objects.filter(
        recorded_by=witness.recorded_by, subject=scope.subject, said_at__gte=witness.said_at
    )
    if existing := next((grant for grant in same_order if grant.gates == sorted(scope.gates)), None):
        return existing
    return OwnerGrant.objects.record(
        quote=quote,
        source=witness.source,
        recorded_by=witness.recorded_by,
        scope=scope,
        witness=GrantWitness(said_at=witness.said_at, quote_found=True),
    )


def _record_merge_order(overlay: str, message: OwnerMessage, backend: object) -> None:
    """A grant naming the approval gate for each merge request an order names; what it leaves open is asked about."""
    order = merge_order(message.text)
    observe(Kind.MERGE_ORDER, merge_order_view(message.text), order is not None)
    if order is None:
        return
    from teatree.core.answering.owner_grant_scope import merge_order_subjects

    try:
        subjects = merge_order_subjects(overlay, message.channel, message.thread_ts, order)
        for subject in subjects.urls:
            _record(
                quote=message.text,
                witness=_Witness.of_message(message),
                scope=GrantScope(gates=(PRODUCT_APPROVAL_GATE,), subject=subject),
            )
        if subjects.unresolved:
            _ask_which(subjects.question(), message, backend)
    except Exception:
        logger.exception("The owner's merge order %s could not be recorded as a grant", message.ts)


def _ask_which(question: str, message: OwnerMessage, backend: object) -> None:
    _reply(question, message, backend, key=f"merge-order:{message.channel}:{message.ts}")


def _reply(text: str, message: OwnerMessage, backend: object, *, key: str, in_thread: bool = False) -> "NotifyOutcome":
    """One answer to the owner through notify, once per *key*; *in_thread* replies in the message's thread."""
    from teatree.core.modelkit.notify_policy import NotifyAudience
    from teatree.core.notify import NotifyKind, NotifyOptions, notify_user_outcome

    options = NotifyOptions(
        backend=cast("MessagingBackend", backend),
        user_id=message.user,
        requested_push=True,
        thread_ts=message.ts if in_thread else "",
        linkify=not in_thread,
    )
    return notify_user_outcome(
        text, kind=NotifyKind.ANSWER, idempotency_key=key, audience=NotifyAudience.ADMIN_DELIVERY, options=options
    )


def _record_ordered_texts(overlay: str, message: OwnerMessage, backend: object) -> None:
    """The owner's order, in their own chat, to post on a named merge request: it names the text to post."""
    from teatree.core.answering.coordinator_actions import unquoted_words
    from teatree.core.answering.on_behalf_order import AdminOrder
    from teatree.core.answering.ordered_text import OrderReply, bind_held_post, record_ordered_text
    from teatree.core.answering.owner_grant_scope import merge_order_subjects
    from teatree.core.modelkit.merge_order import Act, bare_post_numbers, on_behalf_order
    from teatree.core.overlay_repos import watched_repositories

    slack = cast("MessagingBackend", backend)
    words = unquoted_words(message.text)
    asked = on_behalf_order(words)
    numbers = bare_post_numbers(words)
    ordered = asked is not None and Act.POST in asked.acts
    if not (ordered or numbers) or slack.open_dm(message.user) != message.channel:
        return
    order = AdminOrder(message.user, message.channel, message.ts, message.thread_ts, message.text)

    def say(line: str) -> "NotifyOutcome":
        key = f"ordered-text:{message.channel}:{message.ts}:{hashlib.sha256(line.encode()).hexdigest()[:16]}"
        return _reply(line, message, backend, key=key, in_thread=True)

    def grant(subject: str) -> OwnerGrant | None:
        scope = GrantScope(gates=(ORDERED_TEXT_GATE,), subject=subject)
        return _record(quote=message.text, witness=_Witness.of_message(message), scope=scope)

    try:
        if asked is not None and ordered:
            named = merge_order_subjects(overlay, message.channel, message.thread_ts, asked.named).urls
            record_ordered_text(slack, order, merge_requests=tuple(named), action=Act.POST.value, grant=grant)
        watched = watched_repositories(overlay) if numbers else frozenset()
        for number in numbers:
            bind_held_post(
                order,
                number,
                action=Act.POST.value,
                watched=watched,
                reply=OrderReply(say, grant),
            )
    except Exception:
        logger.exception("The text the owner's order %s refers to could not be recorded", message.ts)


def _record_admin_order(overlay: str, message: OwnerMessage, backend: object) -> None:
    """An admin's order to post or approve in their name is the authorization; one naming nothing is answered why."""
    from teatree.core.answering.coordinator_actions import unquoted_words
    from teatree.core.answering.on_behalf_order import AdminOrder, record_admin_order

    words = unquoted_words(message.text)
    observe(Kind.ON_BEHALF_ORDER, on_behalf_view(words, message.user), on_behalf_act(words))
    order = AdminOrder(message.user, message.channel, message.ts, message.thread_ts, message.text)
    try:
        record = record_admin_order(overlay, cast("MessagingBackend", backend), order)
    except Exception:
        logger.exception("The admin's order %s could not be recorded as an authorization", message.ts)
        return
    if record is not None and record.reply:
        _ask_which(record.reply, message, backend)


def record_owner_message(*, overlay: str, backend: object, message: OwnerMessage) -> OwnerGrant | None:
    """The grant for an order the verified owner wrote in a thread; a refusal or a question records none."""
    _record_admin_order(overlay, message, backend)
    if not is_the_owner(message.user, configured_owner_id(backend)):
        return None
    _record_merge_order(overlay, message, backend)
    _record_ordered_texts(overlay, message, backend)
    if not _is_an_order(message.text):
        return None
    from teatree.core.answering.owner_grant_scope import thread_scope

    try:
        return _record(
            quote=message.text,
            witness=_Witness.of_message(message),
            scope=thread_scope(overlay, message.channel, message.thread_ts),
        )
    except Exception:
        logger.exception("The owner's message %s could not be recorded as a grant", message.ts)
        return None


def _read_back(gates: tuple[str, ...], subject: str) -> str | None:
    """Why the writers of *gates* would not accept the action on *subject*, or ``None`` when they all would."""
    refused = next((gate for gate in gates if _WRITER_CHECKS[gate](subject) is None), None)
    return None if refused is None else f"the {refused} check would not accept a grant on {subject}"


class AnswerGrants:
    """The one gate on whether an answer records a standing permission: an admin's own words, typed by them."""

    @staticmethod
    def allowed(bound: BoundAnswer, backend: object) -> bool:
        return bound.typed_in in _TYPED_BY_THE_PERSON and AnswerGrants._by_an_admin(bound.verified_person, backend)

    @staticmethod
    def _by_an_admin(identity: str, chat: object) -> bool:
        """Whether the person *identity* names is an admin; a chat account is one of that person's identities."""
        platform, _, handle = identity.partition(":")
        in_chat = platform == "slack" and is_the_owner(handle, configured_owner_id(chat))
        return in_chat or sender_level(identity) is AskerLevel.ADMIN

    @staticmethod
    def note_none(card: DeferredQuestion, bound: BoundAnswer) -> None:
        """One trail line on *card* when a yes that would grant a permission was typed through a tool or command."""
        from teatree.core.answering.owner_grant_scope import answers_yes, card_scope

        if bound.typed_in in _TYPED_BY_THE_PERSON or card.audience != DeferredQuestion.Audience.ADMIN_QUESTION:
            return
        if not answers_yes(card, bound.answer) or card_scope(card) is None:
            return
        DeferredQuestionAudit.objects.create(
            question=card, action=NO_GRANT, note="settled through a tool; no standing permission recorded"
        )


def holds_card_open(bound: BoundAnswer, backend: object) -> bool:
    """Record the grant the owner's answer to *bound* gives; ``True`` when its writer would still refuse it.

    Only a grant that names a writer's gate is read back and can hold the card; a wildcard grant is recorded
    best effort and never keeps a card open.
    """
    if bound.question.audience != DeferredQuestion.Audience.ADMIN_QUESTION or not AnswerGrants.allowed(bound, backend):
        return False
    from teatree.core.answering.owner_grant_scope import answers_yes, card_scope, named_gates

    question = bound.question
    if not answers_yes(question, bound.answer) or (scope := card_scope(question)) is None:
        return False
    gates = named_gates(scope)
    try:
        with transaction.atomic():
            grant = _record(quote=bound.answer, witness=_Witness.of_answer(bound), scope=scope)
            gap = "the answer records no grant" if grant is None else _read_back(gates, scope.subject)
            if gap is not None and gates:
                transaction.set_rollback(True)
    except Exception:
        logger.exception("The owner's answer to card %s could not be recorded as a grant", question.pk)
        gap = "recording the grant failed"
    if gap is None or not gates:
        return False
    DeferredQuestionAudit.objects.get_or_create(
        question=question,
        action=GRANT_GAP,
        note=gap,
        defaults={"answer_text": bound.answer, "resolver_id": f"{bound.via}:{bound.answered_by}"},
    )
    logger.warning("Card %s stays open: %s", question.pk, gap)
    return True
