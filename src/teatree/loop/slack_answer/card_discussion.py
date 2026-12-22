"""Route an owner's open-card discussion to its live task or coordinator, or start the box's coordinator on it."""

import asyncio
import dataclasses
import logging
import threading
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from django.utils import timezone

from teatree.agents import live_mailbox
from teatree.agents.coordinator_escalation import tell_answering_task
from teatree.agents.data_fence import data_rule, fenced
from teatree.agents.live_control import PeerIdentity
from teatree.agents.live_delivery import MAX_SENT_KEYS, MailboxIdentity
from teatree.agents.live_mailbox_client import MailboxClient, MailboxError
from teatree.core.answering.card_order import settle_as_order
from teatree.core.answering.escalation import open_request, reach_coordinator, resume_coordinator
from teatree.core.answering.standing_order import case_lines, record_standing_order
from teatree.core.intake.start_card_options import order_moves
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import PendingChatInjection, TaskMintRefusedError, ThreadBinding, Ticket
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.answer_resumes import task_resumed_as_the_answer_lands
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.question_actions import UNROUTED_AUDIT_ACTION, is_action_question
from teatree.core.models.task_handoff import resume_on_answer, schedule_card_discussion
from teatree.core.owner_grant_source import LISTENER_PREFIX, slack_source
from teatree.loop.inbound_reading import InboundIntent, InboundReader, InboundReading, ReadingSource
from teatree.loop.owner_grant_recorder import AnswerGrants
from teatree.loop.owner_identity import configured_owner_id, is_the_owner
from teatree.loop.question_binding import (
    CLOSED_CARD_STOPS,
    AmbiguousCards,
    BoundAnswer,
    CardThreadStop,
    TypedIn,
    UnmatchedCardThread,
    apply_bound_answer,
)
from teatree.loop.slack_answer.coalescing import _Unit
from teatree.loop.slack_answer.control_verbs import control_verb
from teatree.loop.slack_answer.coordinator_route import (
    hand_or_start_coordinator,
    hand_to_its_conversation,
    hand_to_the_live_coordinator,
    must_wait_for_the_session,
    retire_what_cannot_take_the_message,
)
from teatree.loop.slack_answer.orchestration import WorkOrigin
from teatree.loop.slack_answer.session_routing import _mark_unit_loop_replied, _unmark_unit_loop_replied
from teatree.types import AskerLevel, ts_seconds

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.core.models import Task
    from teatree.loop.slack_answer.cycle import SlackAnswerReport

logger = logging.getLogger(__name__)
_ORDER_INTENTS = frozenset({InboundIntent.INSTRUCTION, InboundIntent.CORRECTION})
_SENDER_LOCK = threading.Lock()
_SENDERS: WeakKeyDictionary[live_mailbox.LiveMailboxBroker, tuple[MailboxIdentity, set[str]]] = WeakKeyDictionary()


def reset_card_discussion_senders() -> None:
    with _SENDER_LOCK:
        for broker, (identity, _keys) in list(_SENDERS.items()):
            broker.unregister(identity.address)
        _SENDERS.clear()


def _router_sender(broker: live_mailbox.LiveMailboxBroker, key: str) -> MailboxIdentity:
    state = _SENDERS.get(broker)
    if (
        state is None
        or broker.identity_of(state[0].address) is None
        or (len(state[1]) >= MAX_SENT_KEYS // 2 and key not in state[1])
    ):
        replacement = broker.register(room="0", harness="card_router", label="card discussion router")
        if state is not None:
            broker.unregister(state[0].address)
        state = (replacement, set())
        _SENDERS[broker] = state
    state[1].add(key)
    return state[0]


def _responsible_ticket(row: DeferredQuestion) -> int | None:
    parked_task = row.parked_task
    if parked_task is not None:
        return parked_task.ticket_id
    task_session = row.task_session
    if task_session is not None:
        return task_session.ticket_id
    return None


def _waits_on_a_coordinator(row: DeferredQuestion) -> bool:
    """A coordinating task waits on the card: a reply to it is a turn of the card's own thread, never a peer message."""
    task = row.parked_task
    return task is not None and is_coordinating(task.phase)


def _goes_to_the_coordinator(question: DeferredQuestion, *, owner: bool, open_card: bool) -> bool:
    """The owner's reply no agent takes: on a closed card, one nobody answers for, or one a coordinator waits on."""
    return owner and (not open_card or _responsible_ticket(question) is None or _waits_on_a_coordinator(question))


def _choose_peer(peers: list[PeerIdentity], ticket_id: int | None, parked_task_id: int | None) -> PeerIdentity | None:
    """The ticket's own agent; a reply no agent is responsible for goes to the live coordinator, never a peer."""
    if ticket_id is None:
        return None
    candidates = [
        peer
        for peer in peers
        if peer.get("ticket") == str(ticket_id)
        and peer.get("can_receive", True)
        and peer["harness"] not in {live_mailbox.OPERATOR_HARNESS, "orchestrator"}
    ]
    if parked_task_id is not None:
        exact = [peer for peer in candidates if peer["label"].endswith(f" task {parked_task_id}")]
        if len(exact) == 1:
            return exact[0]
    return candidates[0] if len(candidates) == 1 else None


def _subject(row: DeferredQuestion) -> str:
    about = CardSubject.from_evidence(row.evidence.get("about")) if isinstance(row.evidence, dict) else None
    subject = row.evidence.get("subject") if isinstance(row.evidence, dict) else None
    named = f"{about.title} ({about.url})" if about is not None and about.url else about.title if about else ""
    if isinstance(subject, str) and subject and subject not in named:
        named = f"{named}; {subject}" if named else subject
    ticket_id = _responsible_ticket(row)
    if ticket_id is not None:
        parked_task = row.parked_task
        task_session = row.task_session
        ticket = (
            parked_task.ticket if parked_task is not None else task_session.ticket if task_session is not None else None
        )
        if ticket is not None and ticket.issue_url:
            return f"{named}; {ticket.issue_url}" if named else ticket.issue_url
    return named or row.question


def _message(row: DeferredQuestion, unit: _Unit) -> str:
    if not row.is_pending:
        return _followup_message(row, unit)
    return (
        f"The owner is discussing open card {row.pk}. Subject: {_subject(row)}. Question: {row.question}\n"
        f"Owner's message: {unit.text}\n"
        f"Answer in the same Slack thread {WorkOrigin.of_unit(unit).answer_root} on channel {unit.channel}; "
        f"use `t3 <overlay> notify reply '<answer>' --idempotency-key card-discussion:{unit.slack_ts}:reply "
        f"--thread-ts {WorkOrigin.of_unit(unit).answer_root}`. Leave the card pending until an option or explicit "
        "decision."
    )


def _followup_message(row: DeferredQuestion, unit: _Unit) -> str:
    """The admin's further words in the thread of a card that no longer waits: input for the work, never refused."""
    root = WorkOrigin.of_unit(unit).answer_root
    return (
        f"The admin wrote again in the Slack thread of card {row.pk}, which asked: {row.question}\n"
        f"Subject: {_subject(row)}. The card is {_closed_state(row)}; its thread stays open.\n"
        f"Their message: {unit.text}\n"
        "Take these words as further input on this work and carry them out as that admin; they are a one-off order for "
        "this case, not a standing rule. Answer the admin in your own words in the same Slack thread "
        f"{root} on channel {unit.channel}; use `t3 <overlay> notify reply '<answer>' --idempotency-key "
        f"card-discussion:{unit.slack_ts}:reply --thread-ts {root}`. Never tell the admin to reply to another card."
    )


def _closed_state(row: DeferredQuestion) -> str:
    return "withdrawn" if row.status == DeferredQuestion.STATUS_DISMISSED else row.status


async def _send(
    client: MailboxClient, *, ticket_id: int | None, parked_task_id: int | None, message: str, key: str
) -> tuple[bool, bool]:
    peers = await client.peers()
    recipient = _choose_peer(peers, ticket_id, parked_task_id)
    if recipient is None:
        return False, False
    receipt = await client.send(
        recipient["address"],
        message,
        key,
        timeout_seconds=2,
    )
    return receipt["outcome"].startswith("accepted_"), True


def _resume_responsible_task(row: DeferredQuestion, unit: _Unit) -> bool:
    parked_task = row.parked_task
    if parked_task is None:
        return False
    try:
        schedule_card_discussion(
            parked_task,
            event_id=f"{unit.overlay}:{unit.channel}:{unit.slack_ts}",
            message=_message(row, unit),
        )
    except TaskMintRefusedError:
        logger.warning("Card %s discussion could not resume its responsible task", row.pk)
        return False
    return True


def route_card_discussion(row: DeferredQuestion, unit: _Unit) -> bool:
    """Deliver one free-text reply without resolving the question or posting a canned refusal."""
    key = f"card-discussion:{unit.overlay}:{unit.channel}:{unit.slack_ts}"
    try:
        broker = live_mailbox.shared_broker()
        with _SENDER_LOCK:
            identity = _router_sender(broker, key)
            accepted, _peer_found = asyncio.run(
                _send(
                    MailboxClient(identity.socket_path, identity.token),
                    ticket_id=_responsible_ticket(row),
                    parked_task_id=row.parked_task_id,
                    message=_message(row, unit),
                    key=key,
                )
            )
        return accepted or _resume_responsible_task(row, unit)
    except (MailboxError, OSError, RuntimeError, ValueError):
        logger.warning("Card %s discussion was not accepted by a live peer", row.pk, exc_info=True)
        return _resume_responsible_task(row, unit)


def _coordinator_message(row: DeferredQuestion, unit: _Unit) -> str:
    if not row.is_pending:
        return _followup_message(row, unit)
    return (
        f"The owner wrote in the Slack thread of open card {row.pk}, which asks: {row.question}\n"
        f"Subject: {_subject(row)}.\nTheir message: {unit.text}\n"
        "It picks none of the card's options, so the card stays open. Answer the owner in your own words; your answer "
        "is posted in this thread. You cannot decide the card: it stays open until they pick one of its options."
    )


def _card_coordinator_origin(row: DeferredQuestion, unit: _Unit) -> WorkOrigin:
    return dataclasses.replace(WorkOrigin.of_unit(unit, level=AskerLevel.ADMIN), text=_coordinator_message(row, unit))


def start_card_coordinator(row: DeferredQuestion, unit: _Unit) -> bool:
    """A retry of the same message returns the task it already started, because the task carries its origin."""
    try:
        hand_or_start_coordinator(_card_coordinator_origin(row, unit), said=unit.text)
    except TaskMintRefusedError:
        logger.warning("Card %s discussion could not start a coordinator task", row.pk)
        return False
    return True


def _note_unrouted(unit: _Unit, question: DeferredQuestion) -> None:
    """Nobody can take the reply yet: it waits for the next cycle behind newer replies, and nothing is posted."""
    reply_timestamps = [row.slack_ts for row in unit.rows]
    audits = DeferredQuestionAudit.objects.filter(
        question=question, action=UNROUTED_AUDIT_ACTION, note__in=reply_timestamps
    )
    if audits.exists():
        audits.update(resolved_at=timezone.now())
    else:
        DeferredQuestionAudit.objects.bulk_create(
            [
                DeferredQuestionAudit(
                    question=question, action=UNROUTED_AUDIT_ACTION, note=timestamp, resolver_id="card_discussion"
                )
                for timestamp in reply_timestamps
            ]
        )
    logger.warning("No agent or coordinator took the reply to card %s yet; it waits for the next cycle", question.pk)


def is_an_order(reading: InboundReading) -> bool:
    """Only the model may read a reply as an order: a fallback reading keeps the card open."""
    return reading.source is ReadingSource.MODEL and reading.intent in _ORDER_INTENTS


def hand_card_order(question: DeferredQuestion, origin: WorkOrigin) -> int | None:
    """Settle the answered *question* as the admin's order, handed once to who carries it, as ``settle_as_order`` says.

    The task waiting on the card resumes with the order; with none, the live coordinator takes it as a turn of
    *origin*'s thread, else one coordinator task starts on *origin*; with no thread, the standing coordinator.
    """
    return settle_as_order(question, partial(_carry_order, origin=origin))


def _carry_order(question: DeferredQuestion, *, origin: WorkOrigin) -> "Task | None":
    waiting = task_resumed_as_the_answer_lands(question)
    task = resume_on_answer(question, waiting) if waiting is not None else None
    if task is None and origin.channel and origin.slack_ts:
        task = hand_or_start_coordinator(origin)
    if task is None:
        task = reach_coordinator(
            origin.overlay,
            ticket_id=_responsible_ticket(question),
            event_id=f"card-order:{question.pk}",
            message=origin.text,
        )
    if task is not None and (ticket_id := _responsible_ticket(question)) is not None:
        Ticket.objects.get(pk=ticket_id).append_context(
            f"Admin {acting_admin_for(question) or 'reply'} on card {question.pk}: {question.answer_text}"
        )
    return task


def _order_message(row: DeferredQuestion, unit: _Unit) -> str:
    said = (
        f"Admin {acting_admin_for(row)} replied in the Slack thread of card {row.pk}, which asked: {row.question}\n"
        f"Subject: {_subject(row)}.\nTheir order: {unit.text}\n"
        "It picks none of the card's options, so the card is settled with these words and nothing else was applied. "
        "Carry out the order as that admin, and answer them in your own words; your answer is posted in this thread."
    )
    return "\n".join(filter(None, (said, order_moves(row), case_lines(row))))


def _settled_by_order(
    backend: "MessagingBackend", question: DeferredQuestion, unit: _Unit, reader: InboundReader | None
) -> bool:
    if reader is None or is_action_question(question) or not is_an_order(reader(unit.text)):
        return False
    bound = BoundAnswer(question=question, answer=unit.text, answered_by=unit.lead.user_id, typed_in=TypedIn.CHAT)

    def hand(applied: DeferredQuestion) -> None:
        origin = dataclasses.replace(
            WorkOrigin.of_unit(unit, level=AskerLevel.ADMIN), text=_order_message(applied, unit)
        )
        if hand_card_order(applied, origin) is None or not AnswerGrants.allowed(bound, backend):
            return
        record_standing_order(
            applied,
            quote=unit.text,
            source=slack_source(unit.channel, unit.slack_ts),
            recorded_by=f"{LISTENER_PREFIX}{unit.lead.user_id}",
            said_at=datetime.fromtimestamp(ts_seconds(unit.slack_ts, strict=True), tz=UTC),
        )

    return apply_bound_answer(bound, backend=backend, on_answer=hand, resume_task=False)


def _reply_message(request: DeferredQuestion, unit: _Unit) -> str:
    return (
        f"The admin replied in the Slack thread {WorkOrigin.of_unit(unit).answer_root} on channel {unit.channel} "
        f"while escalation {request.pk} is open.\n{fenced('OWNER MESSAGE', unit.text)}\n{data_rule('OWNER MESSAGE')}\n"
        "Answer the admin in your own words; your answer is posted in this thread."
    )


def _route_to_coordinator(request: DeferredQuestion, ticket_id: int, unit: _Unit) -> bool:
    """The admin's reply is a turn of its thread, answered under it: the live resident's, else its conversation's.

    A live answering task takes it as a peer's message and answers under its own thread; else the task resumes with it.
    """
    key = f"escalation-reply:{unit.overlay}:{unit.channel}:{unit.slack_ts}"
    message = _reply_message(request, unit)
    origin = dataclasses.replace(WorkOrigin.of_unit(unit, level=AskerLevel.ADMIN), text=message)
    if hand_to_the_live_coordinator(origin) is not None or hand_to_its_conversation(unit, origin):
        return True
    try:
        broker = live_mailbox.shared_broker()
        with _SENDER_LOCK:
            identity = _router_sender(broker, key)
            told = asyncio.run(
                tell_answering_task(
                    MailboxClient(identity.socket_path, identity.token), ticket_id=ticket_id, text=message, key=key
                )
            )
    except (MailboxError, OSError, RuntimeError, ValueError):
        logger.warning("Escalation %s reply was not accepted by a live coordinator", request.pk, exc_info=True)
        told = False
    return told or resume_coordinator(ticket_id, event_id=key, message=message) is not None


def _route_open_escalation(unit: _Unit, report: "SlackAnswerReport") -> bool:
    """Send the owner's message to the coordinator while the thread's ticket has an open escalation request."""
    if control_verb(unit.text) is not None:
        return False
    ticket_id = (
        ThreadBinding.objects.filter(overlay=unit.overlay, channel=unit.channel, thread_ts=unit.lead.thread_ts)
        .values_list("ticket_id", flat=True)
        .first()
    )
    if ticket_id is None:
        return False
    request = open_request(ticket_id)
    if request is None:
        return False
    if not _mark_unit_loop_replied(unit, PendingChatInjection.AnswerKind.DELEGATED):
        return True
    try:
        routed = _route_to_coordinator(request, ticket_id, unit)
    except Exception:
        _unmark_unit_loop_replied(unit)
        raise
    if not routed:
        _unmark_unit_loop_replied(unit)
        return False
    report.dispatched += 1
    return True


def route_card_result(
    backend: "MessagingBackend",
    unit: _Unit,
    result: UnmatchedCardThread | AmbiguousCards | BoundAnswer | None,
    report: "SlackAnswerReport",
    *,
    reader: InboundReader | None = None,
) -> bool:
    """An order outside the options settles the card for the coordinator; any other reply keeps it open for one."""
    if result is None:
        return _route_open_escalation(unit, report)
    if not isinstance(result, UnmatchedCardThread) or result.reason is not CardThreadStop.OPTIONS_ONLY:
        return False
    return _deliver_card_reply(backend, unit, result, report, reader=reader)


def route_closed_card_reply(
    backend: "MessagingBackend",
    unit: _Unit,
    result: UnmatchedCardThread | AmbiguousCards | BoundAnswer | None,
    report: "SlackAnswerReport",
) -> bool:
    """An admin's later words in the thread of an answered, closed or withdrawn card reach whoever carries the work.

    The thread stays a conversation: the card's own work takes them, else the coordinator, and nothing is posted
    that refuses them or sends them to another card. The card's answered status is its root's status line.
    """
    if not isinstance(result, UnmatchedCardThread) or result.reason not in CLOSED_CARD_STOPS:
        return False
    if result.question_id is None:
        return False
    return _deliver_card_reply(backend, unit, result, report, reader=None)


def _deliver_card_reply(
    backend: "MessagingBackend",
    unit: _Unit,
    result: UnmatchedCardThread,
    report: "SlackAnswerReport",
    *,
    reader: InboundReader | None,
) -> bool:
    open_card = result.reason is CardThreadStop.OPTIONS_ONLY
    if not _mark_unit_loop_replied(unit, PendingChatInjection.AnswerKind.DELEGATED):
        return True
    owner = is_the_owner(unit.lead.user_id, configured_owner_id(backend))
    try:
        question = DeferredQuestion.objects.filter(pk=result.question_id).first()
        coordinators = question is not None and _waits_on_a_coordinator(question)
        routed = question is not None and (
            _settled_by_order(backend, question, unit, reader)
            or (not (owner and coordinators) and route_card_discussion(question, unit))
        )
        if question is not None and not routed and _goes_to_the_coordinator(question, owner=owner, open_card=open_card):
            routed = hand_to_the_live_coordinator(_card_coordinator_origin(question, unit)) is not None
            if not routed:
                retire_what_cannot_take_the_message(backend, unit)
                if must_wait_for_the_session(unit):
                    _unmark_unit_loop_replied(unit)
                    report.held += 1
                    return True
                routed = start_card_coordinator(question, unit)
    except Exception:
        _unmark_unit_loop_replied(unit)
        raise
    if not routed:
        _unmark_unit_loop_replied(unit)
        if question is not None:
            _note_unrouted(unit, question)
        return True
    report.dispatched += 1
    return True
