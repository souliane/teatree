"""When an unanswered owner question is next re-asked, and the idempotency key of that bump."""

import datetime as dt

from teatree.core.modelkit.fibonacci import fibonacci_bump_index
from teatree.types import ts_seconds

#: The unit of the per-question bump schedule: 1, 2, 4, 7, 12 … hours after the first post.
REASK_UNIT = dt.timedelta(hours=1)

#: Re-asks and first cards wait from 22:00 until 08:00 in the owner's zone, except a card that blocks a merge.
OWNER_QUIET_FROM = dt.time(22, 0)
OWNER_QUIET_UNTIL = dt.time(8, 0)

#: Prefix of the ``BotPing`` idempotency key a re-ask writes.
REASK_KEY_PREFIX = "reask:"

#: The first line of the daily reminder naming each card that waits in the admin card channel.
REMINDER_HEAD = "These cards wait for an admin here:"
REMINDER_KEY_PREFIX = "admin-card-reminder:"


def bump_due(first_posted_at: dt.datetime, *, now: dt.datetime) -> int:
    """Which bump a question first posted at *first_posted_at* is due at *now* — ``0`` while none is.

    A question is reminded until it is answered: the gap between bumps WIDENS (1, 1, 2, 3, 5 … hours)
    instead of repeating, so a question nobody can answer yet stops costing the owner a notification
    an hour forever and is still never forgotten. Derived from the first post, so a bump needs no
    stored counter and a question answered at any point simply leaves the pending set.

    Index ``0`` is the first post itself — bumping it again immediately would double-post
    the same question.
    """
    return fibonacci_bump_index((now - first_posted_at) / REASK_UNIT)


def owner_quiet_at(local_time: dt.time) -> bool:
    """Whether *local_time* (in the owner's zone) lies in the re-ask hold window."""
    return local_time >= OWNER_QUIET_FROM or local_time < OWNER_QUIET_UNTIL


def first_posted_at(slack_ts: str, created_at: dt.datetime) -> dt.datetime:
    """When a question first reached the owner: its Slack ``ts`` is the post's epoch time, else the row's creation."""
    try:
        return dt.datetime.fromtimestamp(ts_seconds(slack_ts, strict=True), tz=dt.UTC)
    except (ValueError, OverflowError, OSError):
        return created_at


def reask_key(notify_ref: str, gap: int) -> str:
    """The bump's idempotency key — the question AND the widening-gap bump it is sending."""
    return f"{REASK_KEY_PREFIX}{notify_ref}:{gap}"
