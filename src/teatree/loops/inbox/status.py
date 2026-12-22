"""The inbox loop's status line: what the owner-reply drain still holds, and how late replies were recorded."""

import time
from datetime import timedelta

from django.utils import timezone

from teatree.backends.slack import receiver
from teatree.backends.slack.queue_slice import SlicedQueue, slack_seconds
from teatree.core.models import PendingChatInjection

LATE_REPLY_SECONDS = 120
LATE_REPLY_WINDOW = timedelta(days=7)


def late_reply_count() -> int:
    recorded = PendingChatInjection.objects.filter(received_at__gte=timezone.now() - LATE_REPLY_WINDOW)
    return sum(
        1
        for stamp, received_at in recorded.values_list("slack_ts", "received_at")
        if (posted := slack_seconds(stamp)) is not None and received_at.timestamp() - posted > LATE_REPLY_SECONDS
    )


def inbox_status() -> str:
    queue = SlicedQueue(receiver.default_queue_path()).status()
    oldest = "-" if queue.oldest_ts is None else f"{max(0, int(time.time() - queue.oldest_ts))}s"
    return (
        f"events queued {queue.depth}, oldest {oldest}, cursor {queue.cursor}, "
        f"recorded over {LATE_REPLY_SECONDS}s late this week {late_reply_count()}"
    )
