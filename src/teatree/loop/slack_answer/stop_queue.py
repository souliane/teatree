"""What the owner's stop word leaves behind: their messages still waiting for the session it just stopped."""

from typing import TYPE_CHECKING

from teatree.core.models import PendingChatInjection, ThreadBinding
from teatree.loop.slack_answer.coordinator_conversation import (
    conversation_of,
    is_coordinator_conversation,
    recent_dm_conversation,
)

if TYPE_CHECKING:
    from teatree.loop.slack_answer.coalescing import _Unit


def drop_waiting_messages(unit: "_Unit") -> int:
    """Retire the owner's earlier unanswered messages in the stopped conversation, so none restarts a session.

    A stop in a thread drops that thread's and the top-level messages that were waiting to continue the same
    conversation; a top-level stop drops the DM's top-level messages and those in coordinator threads. A message
    sent after the stop is not touched.
    """
    waiting = PendingChatInjection.loop_unreplied().filter(
        channel=unit.channel,
        user_id=unit.lead.user_id,
        received_at__lte=unit.lead.received_at,
    )
    waiting = waiting.exclude(pk__in=[row.pk for row in unit.rows])
    thread = unit.lead.thread_ts
    if thread:
        stopped = conversation_of(unit)
        continuing = recent_dm_conversation(unit.overlay, unit.channel)
        joins_it = stopped is not None and continuing is not None and _same_conversation(stopped, continuing)
        candidates = [
            row for row in waiting if (row.thread_ts or row.slack_ts) == thread or (joins_it and _is_top_level(row))
        ]
    else:
        candidates = [row for row in waiting if _in_a_coordinator_conversation(unit, row)]
    dropped = 0
    for row in candidates:
        if row.mark_loop_replied(PendingChatInjection.AnswerKind.ACK):
            row.observe_confirmed_loop_reply()
            dropped += 1
    return dropped


def _same_conversation(stopped: ThreadBinding, continuing: ThreadBinding) -> bool:
    """Whether the stopped thread is the DM conversation top-level messages wait for.

    An older conversation row of its own is one conversation however many threads it holds; on the standing row
    every thread shares the ticket, so only the very thread the DM's latest coordinator answers in counts.
    """
    if continuing.ticket.is_standing_conversation():
        return continuing.pk == stopped.pk
    return continuing.ticket_id == stopped.ticket_id


def _is_top_level(row: PendingChatInjection) -> bool:
    return not row.thread_ts or row.thread_ts == row.slack_ts


def _in_a_coordinator_conversation(unit: "_Unit", row: PendingChatInjection) -> bool:
    if not row.thread_ts:
        return True
    binding = ThreadBinding.objects.filter(overlay=unit.overlay, channel=row.channel, thread_ts=row.thread_ts).first()
    return binding is not None and is_coordinator_conversation(binding)
