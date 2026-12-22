"""The owner's stop word: cancel their live coordinator conversation and the stopped thread's work, like `tasks cancel`.

A cancelled claimed task loses its lease, so the run's own heartbeat interrupts the live session on its next beat,
sub-agents included; a pending one never starts.
"""

from django.db.models import Q

from teatree.core.coordinator_turn import resident_coordinators
from teatree.core.modelkit.dispatch_origin import dispatch_origin_tag
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import SessionCommand, Task, ThreadBinding
from teatree.core.models.task_cancel_source import record_cancel


def halt_work_tickets(overlay: str, channel: str, thread_ts: str) -> int:
    """Cancel the live tasks of the work tickets bound to one thread, the owner's stop word said inside it."""
    live = list(
        ThreadBinding.bound_tasks(overlay=overlay, channel=channel, thread_ts=thread_ts)
        .filter(status__in=Task.Status.active())
        .exclude(phase=COORDINATING_PHASE)
    )
    for task in live:
        record_cancel(task, "the owner said stop", source="owner")
    return len(live)


def halt_coordinators(overlay: str, channel: str) -> int:
    """Cancel the factory's coordinator and *channel*'s conversation coordinators, and what they dispatched.

    The scope is the one ``must_wait_for_the_session`` waits on, so an admin's stop said in any thread or channel
    reaches the one session that holds the others. The turns they had open end with the stop, so none is replayed.
    """
    conversation = ThreadBinding.conversation_coordinators(overlay=overlay, channel=channel)
    in_scope = Task.objects.filter(
        Q(pk__in=conversation.values("pk")) | Q(pk__in=resident_coordinators(overlay).values("pk"))
    )
    SessionCommand.end_the_open_turns_of(in_scope)
    coordinators = list(in_scope.filter(status__in=Task.Status.active()))
    halted = 0
    for coordinator in coordinators:
        record_cancel(coordinator, "the owner said stop", source="owner")
        halted += 1
    for coordinator in coordinators:
        dispatched = Task.objects.filter(
            execution_reason__startswith=dispatch_origin_tag(coordinator.pk), status__in=Task.Status.active()
        )
        for task in dispatched:
            record_cancel(task, "the owner said stop", source="owner", via_coordinator=coordinator.pk)
            halted += 1
    return halted
