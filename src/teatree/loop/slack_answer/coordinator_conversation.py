"""Which coordinator conversation an owner message continues: its thread's, or the DM's latest one."""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx
from django.db.models import Q
from django.utils import timezone

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.coordinator_turn import resident_coordinators
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import LIMIT_PARKED_PREFIX, Task, ThreadBinding
from teatree.core.models.task_attempt import ADMISSION_HELD_PREFIX, TaskAttempt
from teatree.core.models.task_cancel_source import record_cancel
from teatree.utils.url_slug import slack_conversation_anchor

if TYPE_CHECKING:
    from teatree.loop.slack_answer.coalescing import _Unit

logger = logging.getLogger(__name__)

UNSTARTED_RETIRED_AFTER = timedelta(hours=1)
RETIRED_NOTE = "This request waited an hour without starting. It's saved and will be read with your next request."
_SCAN_LIMIT = 20


def is_coordinator_conversation(binding: ThreadBinding) -> bool:
    """Whether the thread is the owner's coordinator conversation, not a work ticket's thread."""
    return Task.objects.filter(ticket_id=binding.ticket_id, phase=COORDINATING_PHASE).exists()


def reaches_coordinator(binding: ThreadBinding | None) -> bool:
    """Whether an admin's message in *binding*'s thread goes to the coordinator: only where no work ticket is bound.

    A mention of the bot in a ticket's thread is answered by the agent bound to that thread, in that thread.
    """
    return binding is None or is_coordinator_conversation(binding)


def colleague_session_active(overlay: str, channel: str, thread_root: str = "") -> bool:
    """Whether a colleague's coordinator conversation runs there; the admins' resident never holds a colleague."""
    return (
        ThreadBinding.conversation_coordinators(overlay=overlay, channel=channel, thread_root=thread_root)
        .filter(status__in=Task.Status.active())
        .exclude(pk__in=resident_coordinators(overlay).values("pk"))
        .exists()
    )


def never_ran() -> Q:
    """A task with no attempt beyond admission saying why it waits: no worker claimed, ran or parked it."""
    return ~Q(pk__in=TaskAttempt.objects.effective().exclude(error__startswith=ADMISSION_HELD_PREFIX).values("task_id"))


def never_ran_or_parked() -> Q:
    """A task with no attempt beyond admission or a usage-window park: no worker claimed or ran it."""
    return ~Q(
        pk__in=TaskAttempt.objects.effective()
        .exclude(error__startswith=ADMISSION_HELD_PREFIX)
        .exclude(error__startswith=LIMIT_PARKED_PREFIX)
        .values("task_id")
    )


def retire_placeholder_coordinators(overlay: str) -> int:
    """Cancel the admin coordinator tasks that hold no conversation, so a waiting admin message takes their seat.

    A placeholder is the keeper's task: it has no Slack channel, no worker claimed or ran it, and it may sit parked on
    a usage window. Nothing is lost by retiring it, and an admin message waits behind it for ever otherwise.
    """
    waiting = resident_coordinators(overlay).filter(
        never_ran_or_parked(), status=Task.Status.PENDING, claimed_at__isnull=True
    )
    placeholders = [task for task in waiting if not task.slack_answer_context().get("channel")]
    for task in placeholders:
        record_cancel(
            task, "superseded: it holds no conversation, so the admin's waiting message replaces it", source="system"
        )
    return len(placeholders)


def retire_unstarted_coordinators(backend: MessagingBackend, overlay: str, channel: str, thread_root: str = "") -> int:
    """Cancel the coordinator tasks that cannot take a waiting message, so they cannot hold the conversation.

    A conversation's task that no worker picked up for an hour (admission may have held it on the way) goes, and its
    thread gets one line saying so; a placeholder with no conversation goes too, parked or not. A task a worker
    claimed, ran, or parked on a usage window with a conversation is never touched.
    """
    now = timezone.now()
    unstarted = (
        ThreadBinding.conversation_coordinators(overlay=overlay, channel=channel, thread_root=thread_root)
        .filter(
            never_ran(),
            status=Task.Status.PENDING,
            claimed_at__isnull=True,
            created_at__lte=now - UNSTARTED_RETIRED_AFTER,
        )
        .filter(Q(not_before__isnull=True) | Q(not_before__lte=now))
    )
    retired = list(unstarted)
    for task in retired:
        record_cancel(
            task,
            "superseded: no worker picked it up for an hour, so the owner's next message replaces it",
            source="system",
        )
        _tell_its_thread(backend, task, channel)
    return len(retired) + retire_placeholder_coordinators(overlay)


def _tell_its_thread(backend: MessagingBackend, task: Task, channel: str) -> None:
    """Post the retirement line in the retired task's own thread; a refused post is logged, never retried."""
    origin = task.slack_answer_context()
    root = str(origin.get("slack_ts") or "")
    if origin.get("channel") != channel or not root:
        return
    try:
        posted = backend.post_reply(channel=channel, ts=root, text=RETIRED_NOTE).get("ok") is True
    except (OSError, httpx.HTTPError):
        posted = False
    if not posted:
        logger.warning("The retirement line for task %s was not posted in thread %s", task.pk, root)


def recent_dm_conversation(overlay: str, channel: str) -> ThreadBinding | None:
    """The thread of the DM's latest coordinator conversation, however old, opened by a top-level message.

    On the standing row that is the thread the latest coordinator task answers in; on an older row of its own,
    the thread its anchor names.
    """
    recent = (
        ThreadBinding.conversation_coordinators(overlay=overlay, channel=channel)
        .select_related("ticket")
        .order_by("-pk")
    )
    for task in recent[:_SCAN_LIMIT]:
        if task.ticket.is_standing_conversation():
            origin = task.slack_answer_context()
            root = str(origin.get("slack_ts") or "")
            if (
                origin.get("channel") == channel
                and root in (origin.get("coalesced_ts") or [])
                and (
                    binding := ThreadBinding.objects.filter(ticket=task.ticket, channel=channel, thread_ts=root)
                    .select_related("ticket")
                    .first()
                )
            ):
                return binding
            continue
        for binding in task.ticket.slack_threads.filter(channel=channel):
            if task.ticket.issue_url == slack_conversation_anchor(channel=channel, slack_ts=binding.thread_ts):
                return binding
    return None


def running_conversations(overlay: str, channel: str) -> list[ThreadBinding]:
    """The threads of the channel's active coordinators, wherever the next message is written."""
    active = (
        ThreadBinding.conversation_coordinators(overlay=overlay, channel=channel)
        .filter(status__in=Task.Status.active())
        .select_related("ticket")
        .order_by("-pk")[:_SCAN_LIMIT]
    )
    return [
        binding
        for task in active
        for binding in ThreadBinding.of_task(task).filter(channel=channel).select_related("ticket")
    ]


def conversation_of(unit: "_Unit") -> ThreadBinding | None:
    """The conversation *unit* belongs to: its thread's binding, or for a top-level message the DM's recent one."""
    if unit.lead.thread_ts:
        return (
            ThreadBinding.objects.filter(overlay=unit.overlay, channel=unit.channel, thread_ts=unit.lead.thread_ts)
            .select_related("ticket")
            .first()
        )
    return recent_dm_conversation(unit.overlay, unit.channel)
