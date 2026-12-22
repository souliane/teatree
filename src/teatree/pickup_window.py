"""How long a merge request may sit without a push before a personal instance leaves it alone.

No first pass and no restart then works through a backlog; an old one comes back when its author pushes.
"""

from collections.abc import Callable
from datetime import datetime, timedelta

from django.utils import timezone

from teatree.deployment_mode import is_company

PICKUP_DAYS = 14
IDLE = f"no push in {PICKUP_DAYS} days"
PUSH_UNREADABLE = "push time unreadable"


def pickup_window_start() -> datetime | None:
    """The oldest push a personal instance still picks up; ``None`` on a company instance, which has no window."""
    return None if is_company() else timezone.now() - timedelta(days=PICKUP_DAYS)


def outside_pickup_window(last_push: Callable[[], datetime | None]) -> str:
    """Why a personal instance leaves the merge request alone, or ``""``; a company instance does not ask.

    A push time that cannot be read leaves it alone too, said as unread rather than as idle.
    """
    if (start := pickup_window_start()) is None:
        return ""
    pushed = last_push()
    if pushed is None:
        return PUSH_UNREADABLE
    return "" if pushed >= start else IDLE
