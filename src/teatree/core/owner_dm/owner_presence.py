"""Whether the owner is at Slack right now, read from what they did there in the last half hour."""

import datetime as dt

from django.utils import timezone

from teatree.core.modelkit.reask_cadence import first_posted_at
from teatree.core.models import DeferredQuestion, PendingChatInjection
from teatree.core.retention.owner_registry import configured_slack_owner_ids

OWNER_AT_SLACK_WINDOW = dt.timedelta(minutes=30)


def owner_at_slack(*, now: dt.datetime | None = None, seen_for: dt.timedelta = dt.timedelta(0)) -> bool:
    """A message they sent or a card they answered in Slack inside the window.

    A message captured late counts by its send time. ``seen_for`` asks for a sign at least that old, for a check
    that gives the sender that long to react to them.
    """
    now = now or timezone.now()
    since, until = now - OWNER_AT_SLACK_WINDOW, now - seen_for
    if DeferredQuestion.answered_in_slack_between(since, until).exists():
        return True
    written = PendingChatInjection.objects.filter(received_at__gte=since).sent_by_owners(configured_slack_owner_ids())
    return any(
        since <= first_posted_at(row.slack_ts, row.received_at) <= until
        for row in written.only("slack_ts", "received_at")
    )
