"""A coordinating session answers each message as its turn ends, in that message's own channel and thread."""

import logging

from teatree.agents.live_control import UNASKED_TURN
from teatree.agents.live_receipt import ControlOutcome
from teatree.agents.owner_answer import ANSWER_STAMP_ATTEMPTS, NO_THREAD, AnswerThread
from teatree.agents.reactive_envelope_recorders import deliver_answer
from teatree.agents.runner_result import ResultEnvelopeError, parse_result
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.modelkit.db_retry import retry_on_locked
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import PendingChatInjection, SessionCommand, Task
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.thread_binding import AnswerFate

logger = logging.getLogger(__name__)

UNREADABLE_TURN_FINGERPRINT = "coordinator-turn-unreadable"


def deliver_turn_answer(task: Task, turn_text: str, command_id: str = "") -> bool:
    """Deliver *turn_text*'s answer under the message that started the turn; a first turn has no command.

    The turn ends with the fate of its answer: posted, held on a card, nowhere to post, none to post, or unreadable.
    Only a delivery that raised leaves it open, marked so no later turn ends it, and the message is replayed once
    its run is gone.
    """
    ending = SessionCommand.of_the_ending_turn(task, command_id)
    try:
        fate = _deliver_turn_answer(task, turn_text, turn_answer_thread(task, command_id, ending))
    except Exception:
        # A lost stamp replays an answered message once its run is gone, so the write waits out a busy database.
        retry_on_locked(lambda: SessionCommand.lose_answer(ending), attempts=ANSWER_STAMP_ATTEMPTS)
        raise
    retry_on_locked(lambda: SessionCommand.end_turn(ending, fate), attempts=ANSWER_STAMP_ATTEMPTS)
    if fate is AnswerFate.UNREADABLE:
        _make_the_unreadable_turn_known(task, command_id)
    return fate is AnswerFate.POSTED


def _make_the_unreadable_turn_known(task: Task, command_id: str) -> None:
    logger.warning("Task %s: the turn of command %r had no readable result, so nothing was posted", task.pk, command_id)
    KnownIssue.objects.record_reactive(
        HealthSignal(
            fingerprint=f"{UNREADABLE_TURN_FINGERPRINT}:{task.pk}:{command_id}",
            severity=KnownIssue.Severity.WARNING,
            kind="coordinator_turn_unreadable",
            overlay=task.ticket.overlay,
            summary=f"A coordinating turn (task {task.pk}, command {command_id or 'first'}) had no readable result.",
        )
    )


def deliver_written_answer(task: Task, turn_text: str, command_id: str) -> bool:
    """A coordinating turn refused after it wrote its answer still delivers it, in its thread, before any park."""
    return is_coordinating(task.phase) and deliver_turn_answer(task, turn_text, command_id)


def start_queued_turn(task: Task, command_id: str) -> None:
    """The message a busy session queued is now its running turn, so its thread is the one a steer joins."""
    retry_on_locked(lambda: SessionCommand.start_next_turn(task.pk, command_id), attempts=ANSWER_STAMP_ATTEMPTS)


def _deliver_turn_answer(task: Task, turn_text: str, thread: AnswerThread | None) -> AnswerFate:
    try:
        result = parse_result(turn_text)
    except ResultEnvelopeError:
        return AnswerFate.UNREADABLE
    return deliver_answer(task, result, phase=task.phase, message=thread)


def turn_answer_thread(task: Task, command_id: str, ending: list[int]) -> AnswerThread | None:
    """Where a turn's answer goes: under the message that started it, ``None`` being the task's own first message.

    A turn no owner message started (a peer's message, a background report) answers none of them, so its answer is
    a message of its own in the task's channel, never a reply under the thread the task began in, which may be a
    card about something else; an admin's message steered into that turn is answered under its own thread.
    """
    if command_id != UNASKED_TURN:
        return (answer_thread_of(command_id) or NO_THREAD) if command_id else None
    steered = (
        SessionCommand.objects.filter(pk__in=ending, outcome=ControlOutcome.ACCEPTED_CURRENT_TURN)
        .exclude(answer_channel="")
        .order_by("-pk")
        .first()
    )
    if steered is not None:
        return answer_thread_of(steered.command_id)
    channel = str(task.slack_answer_context().get("channel") or "")
    return AnswerThread.top_level(channel) if channel else NO_THREAD


def answer_thread_of(command_id: str) -> AnswerThread | None:
    """Where a follow-up's answer goes: under its stored message, else in the thread its session command recorded."""
    command = SessionCommand.objects.filter(command_id=command_id).first()
    if (message := message_of(command_id, command=command)) is not None:
        return AnswerThread.of_message(message, command_id)
    return AnswerThread.of_command(command) if command is not None and command.answer_channel else None


def message_of(command_id: str, *, command: SessionCommand | None = None) -> PendingChatInjection | None:
    thread = (command.answer_channel, command.answer_thread_ts) if command is not None else ("", "")
    return SessionCommand.message_of(command_id, thread=thread)


def current_turn_thread(task: Task) -> tuple[str, str]:
    """The channel and thread root of the message *task*'s session is answering now, else of its own message."""
    command = SessionCommand.latest_live_turn(task)
    if command is not None and (message := message_of(command.command_id, command=command)) is not None:
        return message.channel, message.thread_ts or message.slack_ts
    if command is not None and command.answer_channel:
        return command.answer_channel, command.answer_thread_ts
    origin = task.slack_answer_context()
    return str(origin.get("channel") or ""), str(origin.get("slack_ts") or "")
