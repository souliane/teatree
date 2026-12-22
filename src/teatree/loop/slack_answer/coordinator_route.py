"""A verified asker's message goes to the coordinator session: no classification, no templated reply.

An admin's message, from any thread or channel, goes to the factory's one resident session; a colleague's goes to the
read-only session of its own conversation.
"""

import dataclasses
import enum
import logging
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from teatree.agents.coordinator_context import handoff_text
from teatree.agents.coordinator_heartbeat import heartbeat_now
from teatree.agents.coordinator_session import current_turn_thread, message_of
from teatree.agents.coordinator_stop import halt_coordinators, halt_work_tickets
from teatree.agents.live_client import (
    LiveClient,
    LiveDeliveryUnknownError,
    LiveOfflineError,
    LiveRefusedError,
    WorkerSessionFacts,
)
from teatree.agents.live_idle import Arrival, idle_policy_for
from teatree.agents.owner_answer import AnswerThread
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.coordinator_turn import (
    every_resident_coordinator,
    is_resident_coordinator,
    resident_coordinator_active,
    resident_coordinators,
)
from teatree.core.factory.dropped_admin_line import record_dropped_admin_line
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.modelkit.question_card import counted
from teatree.core.models import PendingChatInjection, SessionCommand, StartNotApprovedError, Task, ThreadBinding
from teatree.core.models.operator_identity import identity_key
from teatree.core.models.thread_binding import AnswerFate, slack_command_id
from teatree.core.owner_dm.dashboard_channel import standing_in
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.owner_identity import AskerLevel, asker_level
from teatree.loop.slack_answer.control_verbs import is_stop
from teatree.loop.slack_answer.coordinator_conversation import (
    colleague_session_active,
    conversation_of,
    retire_unstarted_coordinators,
    running_conversations,
)
from teatree.loop.slack_answer.coordinator_reaction import react_to_coordinator_dispatch
from teatree.loop.slack_answer.orchestration import (
    WorkOrigin,
    dispatch_work,
    find_coverage,
    open_conversation,
    work_fingerprint,
)
from teatree.loop.slack_answer.session_routing import (
    SLACK_STEER_WAIT_SECONDS,
    _BoundLiveSession,
    _live_session,
    _mark_unit_loop_replied,
    _unmark_unit_loop_replied,
)
from teatree.loop.slack_answer.stop_queue import drop_waiting_messages
from teatree.loop.slack_answer.vocabulary import InboundReaction
from teatree.utils.command_digest import command_digest

if TYPE_CHECKING:
    from teatree.loop.slack_answer.coalescing import _Unit
    from teatree.loop.slack_answer.cycle import SlackAnswerReport

logger = logging.getLogger(__name__)

DELIVERY_UNKNOWN = SessionCommand.UNKNOWN_DELIVERY


class Delivery(enum.StrEnum):
    """How a message reached the live session: sent now, sent again after its turn ended, or already in an open turn."""

    SENT = "sent"
    RESENT = "re-sent"
    ALREADY = "already delivered"
    UNKNOWN = DELIVERY_UNKNOWN


class RouteResult(enum.Enum):
    WAITING = enum.auto()
    SETTLED = enum.auto()
    IN_FLIGHT = enum.auto()


OWNER_INSTRUCTION = InboundReading(
    intent=InboundIntent.INSTRUCTION, answerable=False, work_summary="", source=ReadingSource.HEURISTIC
)


def route_to_coordinator(
    backend: MessagingBackend, unit: "_Unit", report: "SlackAnswerReport", binding: ThreadBinding | None
) -> None:
    """Hand a verified asker's message to the coordinator session and retry an unaccepted dispatch.

    After acceptance only the pending Slack reaction retries.
    """
    del binding
    level = standing_in(unit.channel, unit.lead.user_id, lambda: asker_level(unit.lead.user_id, backend))
    if level is AskerLevel.UNKNOWN or not _mark_unit_loop_replied(unit, PendingChatInjection.AnswerKind.DELEGATED):
        return
    try:
        result = _route(backend, unit, report, level)
        if result is RouteResult.WAITING:
            _unmark_unit_loop_replied(unit)
        elif result is RouteResult.IN_FLIGHT:
            react_to_coordinator_dispatch(backend, unit)
        else:
            for row in unit.rows:
                row.observe_confirmed_loop_reply()
    except Exception:
        _unmark_unit_loop_replied(unit)
        raise


def _route(backend: MessagingBackend, unit: "_Unit", report: "SlackAnswerReport", level: AskerLevel) -> RouteResult:
    if level is AskerLevel.ADMIN and is_stop(unit.text):
        _stop(backend, unit, report)
        return RouteResult.SETTLED
    if delivery := _deliver_to_live_session(unit, level):
        report.steered += delivery is not Delivery.UNKNOWN
        report.already_delivered += delivery is Delivery.ALREADY
        return RouteResult.IN_FLIGHT
    retire_what_cannot_take_the_message(backend, unit)
    if must_wait_for_the_session(unit, level):
        report.held += 1
        return RouteResult.WAITING
    return _dispatch(unit, report, level)


def _open_conversations(unit: "_Unit") -> list[ThreadBinding]:
    """The conversations whose live session may take *unit*: its own thread's first, then the channel's active ones."""
    found = (conversation_of(unit), *running_conversations(unit.overlay, unit.channel))
    return list({conversation.pk: conversation for conversation in found if conversation is not None}.values())


START_APPROVAL_GUARD = "start approval (the message is too old to approve a start)"


def _event_of(unit: "_Unit") -> dict[str, str]:
    return {"user": unit.lead.user_id, "channel": unit.channel, "ts": unit.slack_ts}


def _in_its_thread(unit: "_Unit", conversation: ThreadBinding) -> bool:
    return bool(unit.lead.thread_ts) and unit.lead.thread_ts == conversation.thread_ts


def _stop(backend: MessagingBackend, unit: "_Unit", report: "SlackAnswerReport") -> None:
    """Halt the admin's running conversation, drop what waits in the stopped thread, and say only what is true."""
    thread = unit.lead.thread_ts
    halted = halt_coordinators(unit.overlay, unit.channel)
    if thread:
        halted += halt_work_tickets(unit.overlay, unit.channel, thread)
    dropped = drop_waiting_messages(unit)
    if halted:
        report.stopped += 1
        backend.react(channel=unit.channel, ts=unit.slack_ts, emoji=InboundReaction.STOPPED)
    if dropped or not halted:
        backend.post_reply(channel=unit.channel, ts=thread or unit.slack_ts, text=_stop_receipt(halted, dropped))


def _stop_receipt(halted: int, dropped: int) -> str:
    if not halted:
        done = "Nothing was running here, so there was nothing to stop."
        return f"Nothing was running; dropped {counted(dropped, 'waiting message')}." if dropped else done
    return f"Stopped {counted(halted, 'task')} and dropped {counted(dropped, 'waiting message')}."


def retire_what_cannot_take_the_message(backend: MessagingBackend, unit: "_Unit") -> None:
    if not _own_lane_exists(unit):
        retire_unstarted_coordinators(backend, unit.overlay, unit.channel, unit.lead.thread_ts)


def must_wait_for_the_session(unit: "_Unit", level: AskerLevel = AskerLevel.ADMIN) -> bool:
    """Whether *unit* may not start a coordinator task now, because the session that will take it still runs.

    An admin's message waits while the resident coordinator is alive but could not take it, even as its next turn;
    with no resident coordinator, or one that holds its seat with no live session, it starts a task. A colleague's
    conversation is its own thread's. A reply retires only its own thread's unstarted coordinators;
    a top-level message continues the channel's.
    """
    if _own_lane_exists(unit):
        return False
    if level is AskerLevel.ADMIN:
        return resident_coordinator_active(unit.overlay) and not _resident_is_stale(unit.overlay)
    thread = unit.lead.thread_ts
    return (
        bool(thread)
        and colleague_session_active(unit.overlay, unit.channel, thread)
        and not _an_idle_session_would_take_it(unit, level)
    )


def _resident_is_stale(overlay: str) -> bool:
    """Whether the resident coordinator holds its seat with no beat inside the bound or no session the worker lists."""
    return heartbeat_now(overlay, LiveClient()).stale


def _an_idle_session_would_take_it(unit: "_Unit", level: AskerLevel) -> bool:
    """An idle session gives up its seat only to a task that waits, so a message it did not take must start one."""
    for conversation in running_conversations(unit.overlay, unit.channel):
        try:
            taking = _session_that_takes(unit, conversation, level)
        except LiveRefusedError:
            continue
        if taking is not None and taking[0].facts["state"] == "idle":
            return True
    return False


def _own_lane_exists(unit: "_Unit") -> bool:
    """Whether this very message already has its task, so a retry only repeats the acknowledgement."""
    origin = WorkOrigin.of_unit(unit)
    coverage = find_coverage(
        fingerprint=owner_fingerprint(unit.text),
        slack_ts=origin.slack_ts,
        coalesced_ts=origin.coalesced_ts,
        overlay=origin.overlay,
        text=origin.text,
    )
    return coverage is not None and coverage.is_this_messages_own_lane


def owner_fingerprint(said: str) -> str:
    return work_fingerprint(OWNER_INSTRUCTION, said)


def start_coordinator_task(origin: WorkOrigin, *, said: str, summary: str = "") -> Task:
    """The one way a coordinator task starts: *said* is the owner's words a retry of the same message is matched on.

    *summary* names the work when the start has a subject of its own, and keys its retry on that subject too.
    """
    reading = dataclasses.replace(OWNER_INSTRUCTION, work_summary=summary) if summary else OWNER_INSTRUCTION
    return dispatch_work(
        reading=reading, fingerprint=work_fingerprint(reading, said), origin=origin, phase=COORDINATING_PHASE
    )


def start_resident_coordinator(origin: WorkOrigin, *, said: str) -> Task | None:
    """Start the keeper's or an admin's coordinator, and none while an admin coordinating task is active.

    A card discussion and an intake refinement queue their task behind the resident with ``start_coordinator_task``.
    """
    with transaction.atomic():
        if resident_coordinator_active(origin.overlay):
            return None
        return start_coordinator_task(origin, said=said)


def _dispatch(unit: "_Unit", report: "SlackAnswerReport", level: AskerLevel) -> RouteResult:
    """Start the coordinator task for *unit*, answering in *unit*'s own thread; a retry starts none.

    Behind a resident that holds its seat with no live session the task queues until the seat is freed.
    """
    if not _own_lane_exists(unit):
        origin = WorkOrigin.of_unit(unit, level=level)
        try:
            if level is AskerLevel.ADMIN:
                started = start_resident_coordinator(origin, said=unit.text)
                if started is None and _resident_is_stale(unit.overlay):
                    started = start_coordinator_task(origin, said=unit.text)
            else:
                started = start_coordinator_task(origin, said=unit.text)
        except StartNotApprovedError as refused:
            logger.warning("Slack message %s starts no coordinator: %s", unit.slack_ts, refused)
            record_dropped_admin_line(unit.overlay, _event_of(unit), START_APPROVAL_GUARD)
            return RouteResult.SETTLED
        if started is None:
            report.held += 1
            return RouteResult.WAITING
    report.dispatched += 1
    return RouteResult.IN_FLIGHT


def _deliver_to_live_session(unit: "_Unit", level: AskerLevel) -> Delivery | None:
    """Hand *unit* to the live session that takes it: the resident one for an admin, else its conversation's."""
    origin = WorkOrigin.of_unit(unit, level=level)
    if _unconfirmed_task(origin) is not None:
        return Delivery.UNKNOWN
    if level is AskerLevel.ADMIN:
        return _deliver(origin, taking) if (taking := _resident_that_takes(origin)) is not None else None
    return next(
        filter(None, (_deliver_in(conversation, unit, origin) for conversation in _open_conversations(unit))), None
    )


def _deliver_in(conversation: ThreadBinding, unit: "_Unit", origin: WorkOrigin) -> Delivery | None:
    """Hand *origin* to *conversation*'s live coordinating session when it takes *unit*."""
    if (taking := _session_that_takes(unit, conversation, origin.level)) is None:
        return None
    session, task = taking
    in_its_thread = _in_its_thread(unit, conversation)
    return _deliver(origin, _Taker(session.client, session.facts, task, conversation.ticket_id, in_its_thread))


def hand_to_its_conversation(unit: "_Unit", origin: WorkOrigin) -> bool:
    """The live coordinating session of *unit*'s own conversation takes *origin* as a turn of *unit*'s thread."""
    if (conversation := conversation_of(unit)) is None:
        return False
    try:
        return _deliver_in(conversation, unit, origin) is not None
    except LiveRefusedError as refused:
        logger.warning("The live sessions of Slack message %s could not be listed: %s", unit.slack_ts, refused)
        return False


@dataclasses.dataclass(frozen=True, slots=True)
class _Taker:
    """A live session that takes the message, the ticket its session command is recorded on, and where it was written.

    A busy session steers a message of its running turn's thread into that turn and queues any other as its next one.
    """

    client: LiveClient
    facts: WorkerSessionFacts
    task: Task
    ticket_id: int
    in_its_thread: bool


def hand_to_the_live_coordinator(origin: WorkOrigin) -> Task | None:
    """Give the factory's live coordinator *origin*'s text as a turn; its task, or ``None`` when it cannot."""
    if (pending := _unconfirmed_task(origin)) is not None:
        return pending
    taker = _resident_that_takes(origin)
    return taker.task if taker is not None and _deliver(origin, taker) else None


def _unconfirmed_task(origin: WorkOrigin) -> Task | None:
    command_id = slack_command_id(origin.overlay, origin.channel, origin.slack_ts)
    command = SessionCommand.unconfirmed_deliveries().filter(command_id=command_id).select_related("task").first()
    return command.task if command is not None else None


def hand_or_start_coordinator(origin: WorkOrigin, *, said: str = "", summary: str = "", brief: str = "") -> Task:
    """The live coordinator takes an admin's *origin* as a turn; when it cannot, a coordinator task starts.

    *brief* is the factory's instructions after the words: the turn's tail, or the started task's. Called outside any
    transaction: the hand-over waits on the session while the runner writes the same database.
    """
    if origin.level is AskerLevel.ADMIN:
        turn = dataclasses.replace(origin, text=f"{origin.text}\n\n{brief}") if brief else origin
        if (live := hand_to_the_live_coordinator(turn)) is not None:
            return live
    with transaction.atomic():
        task = start_coordinator_task(origin, said=said or origin.text, summary=summary)
        if brief and brief not in task.execution_reason:
            task.execution_reason = f"{task.execution_reason}\n\n{brief}"
            task.save(update_fields=["execution_reason"])
    return task


def replay_lost_turns() -> int:
    """Give the live resident, once, each message whose turn died with its run; one it cannot take now waits.

    A reservation with a posted answer is closed from the delivery ledger. A lost turn without an answer
    gets one replay, even when its original worker died before posting a receipt.
    """
    replayed = 0
    for command in SessionCommand.lost_turns(every_resident_coordinator()):
        message = message_of(command.command_id, command=command)
        thread = AnswerThread.of_message(message, command.command_id) if message else AnswerThread.of_command(command)
        if (message is not None and message.answered_at is not None) or thread.posted_by(command.task):
            SessionCommand.end_turn([command.pk], AnswerFate.POSTED)
            continue
        origin = WorkOrigin.of_lost_turn(command, message)
        if origin is None:
            logger.warning("Session command %s lost its turn, and its message is too old to replay", command.pk)
            SessionCommand.end_turn([command.pk], AnswerFate.NO_THREAD)
            continue
        taker = _resident_that_takes(origin)
        if taker is not None and _deliver(origin, taker, replaying=command) in {Delivery.SENT, Delivery.RESENT}:
            replayed += 1
    return replayed


def _deliver(origin: WorkOrigin, taker: _Taker, *, replaying: SessionCommand | None = None) -> Delivery | None:
    """Hand *origin* to the live session; the resident's thread is then bound, so a reply there needs no mention.

    *replaying* is the stored command of a lost turn sent again.
    """
    taken = _send(origin, taker, replaying=replaying)
    if (
        taken in {Delivery.SENT, Delivery.RESENT, Delivery.ALREADY}
        and is_resident_coordinator(taker.task)
        and origin.channel
    ):
        bound = ThreadBinding.objects.filter(
            overlay=origin.overlay, channel=origin.channel, thread_ts=origin.answer_root
        )
        if not bound.exists():
            open_conversation(origin=dataclasses.replace(origin, level=AskerLevel.ADMIN), phase=COORDINATING_PHASE)
    return taken


def _prepare_send(
    origin: WorkOrigin, taker: _Taker, *, replaying: SessionCommand | None, digest: str, sending: str
) -> tuple[SessionCommand, Delivery] | None:
    if replaying is not None:
        prepared = replaying.prepare_replay(taker.task, digest=digest, outcome=sending)
        return (prepared, Delivery.SENT) if prepared is not None else None
    task_pk = taker.task.pk
    command, created = SessionCommand.objects.get_or_create(
        command_id=slack_command_id(origin.overlay, origin.channel, origin.slack_ts),
        defaults={
            "ticket_id": taker.ticket_id,
            "task_id": task_pk,
            "text": origin.text,
            "outcome": sending,
            "delivery_digest": digest,
            "answer_channel": origin.channel,
            "answer_thread_ts": origin.answer_root if origin.channel else "",
        },
    )
    if not created:
        if command.is_in_the_open_turn_of(taker.task):
            logger.info("Slack message %s is already in the open turn of task %s", origin.slack_ts, task_pk)
            return command, Delivery.ALREADY
        if command.outcome == DELIVERY_UNKNOWN or command.answer_fate == AnswerFate.STOPPED:
            return command, Delivery.UNKNOWN
    delivery = Delivery.SENT if created else Delivery.RESENT
    unsettled = command.turn_ended_at is None and command.outcome in {"", SessionCommand.SENDING_NEXT_TURN}
    if not created and unsettled:
        if command.task_id != task_pk or command.text != origin.text or command.delivery_digest not in {"", digest}:
            return command, Delivery.UNKNOWN
        if not command.delivery_digest:
            SessionCommand.objects.filter(pk=command.pk, delivery_digest="", delivery_reserved=False).update(
                delivery_digest=digest
            )
    elif not created:
        SessionCommand.objects.filter(pk=command.pk).update(
            outcome=sending,
            delivery_digest=digest,
            delivery_reserved=False,
            reservation_claim="",
            turn_ended_at=None,
            answer_fate="",
            accepted_at="",
            created_at=timezone.now(),
            task_id=task_pk,
            ticket_id=taker.ticket_id,
            replayed_at=None,
        )
        command.refresh_from_db()
    return command, delivery


def _send(origin: WorkOrigin, taker: _Taker, *, replaying: SessionCommand | None) -> Delivery | None:
    """Steer, or follow up, the live coordinator session; how it was delivered, ``None`` when it was refused.

    A command of the same message counts as delivered only while its turn is open in the session taking the message
    now; one whose turn ended, or another session's, is sent again as a new turn.

    A message never costs a new task while a session that takes it exists. The typed outcome is kept on the
    session command, never posted: the coordinator speaks for itself. A refused delivery is dropped so the
    message falls through to a resumed task and is not lost; a refused replay is kept for the next one.
    """
    task_pk = taker.task.pk
    steers = taker.facts["state"] != "idle" and taker.in_its_thread
    # A follow-up still being sent cannot belong to the turn that is ending.
    sending = "" if steers else SessionCommand.SENDING_NEXT_TURN
    turn_input = handoff_text(
        taker.task, channel=origin.channel, root=origin.answer_root, sender=origin.sender_id, message=origin.text
    )
    digest = command_digest(turn_input, "steer" if steers else "follow_up")
    prepared = _prepare_send(origin, taker, replaying=replaying, digest=digest, sending=sending)
    if prepared is None:
        return None
    command, delivery = prepared
    if delivery in {Delivery.ALREADY, Delivery.UNKNOWN}:
        return delivery
    send = taker.client.steer if steers else taker.client.follow_up
    detail = ""
    try:
        receipt = send(task_pk, turn_input, command_id=command.command_id, wait=SLACK_STEER_WAIT_SECONDS)
    except LiveOfflineError:
        logger.warning("The live coordinator was offline for Slack message %s", origin.slack_ts)
        return None if command.settle_refused_send(sending, replaying, offline=True) else Delivery.UNKNOWN
    except LiveDeliveryUnknownError:
        receipt = {"outcome": DELIVERY_UNKNOWN, "code": None, "accepted_at": None}
    except LiveRefusedError as exc:
        detail = str(exc)
        receipt = {"outcome": SessionCommand.REJECTED, "code": exc.code, "accepted_at": None}
    outcome = str(receipt["outcome"])
    if outcome == SessionCommand.REJECTED:
        reason = " ".join(filter(None, (receipt.get("code"), detail))) or "no reason supplied"
        logger.warning(
            "Task %s refused Slack message %s (%d bytes): %s",
            task_pk,
            origin.slack_ts,
            len(turn_input.encode()),
            reason,
        )
        if command.settle_refused_send(sending, replaying):
            return None
        recorded = command.delivery_rows().exclude(answer_fate=AnswerFate.STOPPED).first()
    else:
        logger.info("Slack message %s %s to task %s: %s", origin.slack_ts, delivery.value, task_pk, outcome)
        recorded = command.record_sender_receipt(
            sending, outcome, code=str(receipt.get("code") or ""), accepted_at=str(receipt.get("accepted_at") or "")
        )
    return delivery if recorded and recorded.outcome in SessionCommand.HANDED_TO_LIVE_SESSION else Delivery.UNKNOWN


def _resident_that_takes(origin: WorkOrigin) -> _Taker | None:
    """The factory's live resident session, when it takes *origin*: now when idle, else into or after its turn."""
    resident = resident_coordinators(origin.overlay).filter(status=Task.Status.CLAIMED).select_related("ticket").first()
    if resident is None:
        return None
    client = LiveClient()
    try:
        facts = next((row for row in client.sessions() if row["task"] == resident.pk), None)
    except LiveOfflineError:
        return None
    if facts is None:
        return None
    arrival = Arrival(
        in_its_thread=current_turn_thread(resident) == (origin.channel, origin.answer_root),
        same_asker_level=True,
        same_sender=_sent_by_its_requester(origin.sender_id, resident),
    )
    if not idle_policy_for(resident.phase, resident=True).takes(arrival, idle=facts["state"] == "idle"):
        return None
    return _Taker(client, facts, resident, resident.ticket_id, arrival.in_its_thread)


def _session_that_takes(
    unit: "_Unit", binding: ThreadBinding, level: AskerLevel
) -> tuple[_BoundLiveSession, Task] | None:
    """The conversation's live coordinator session and its task, when its idle policy takes *unit*."""
    try:
        session = _live_session(binding, unit.text)
    except LiveOfflineError:
        return None
    if not isinstance(session, _BoundLiveSession):
        return None
    task = Task.objects.select_related("ticket").filter(pk=session.facts["task"], phase=COORDINATING_PHASE).first()
    if task is None:
        return None
    arrival = Arrival(
        in_its_thread=_in_its_thread(unit, binding),
        same_asker_level=(task.slack_answer_context().get("asker_level") or AskerLevel.UNKNOWN) == level,
        same_sender=_sent_by_its_requester(unit.lead.user_id, task),
    )
    policy = idle_policy_for(task.phase, resident=is_resident_coordinator(task))
    if not policy.takes(arrival, idle=session.facts["state"] == "idle"):
        return None
    return session, task


def _sent_by_its_requester(sender_id: str, task: Task) -> bool:
    try:
        return task.ticket.requested_by == identity_key("slack", sender_id)
    except ValueError:
        return False
