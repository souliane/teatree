"""The metered lane's own admission signal: whether a provider has parked it.

The subscription lane's budget is read from the provider's own rate-limit rows. The metered lane is judged on
one fact only: an uncleared metered ``UsageWindowState`` means the provider already refused it, and re-probing it
is pure burn. No spend ceiling exists to measure against.
"""

import logging
from typing import TYPE_CHECKING, cast

from teatree.core.admission_pressure import MeteredSignal

if TYPE_CHECKING:
    from teatree.core.models.task_attempt import TaskAttempt
    from teatree.core.models.usage_window_state import UsageWindowState

logger = logging.getLogger(__name__)


def read_metered_signal() -> MeteredSignal:
    """The metered lane's active park as one admission signal."""
    from django.apps import apps

    try:
        attempts = cast("type[TaskAttempt]", apps.get_model("core", "TaskAttempt"))
        windows = cast("type[UsageWindowState]", apps.get_model("core", "UsageWindowState"))
        window = windows.objects.active_for_lane(attempts.Lane.METERED)
    except Exception:
        logger.exception("metered usage-window read failed — reporting the lane unparked")
        window = None
    return MeteredSignal(fresh=True, parked=window is not None, park_detail=_park_detail(window))


def _park_detail(window: "object | None") -> str:
    if window is None:
        return ""
    resets_at = getattr(window, "resets_at", None)
    until = f" until {resets_at.isoformat()}" if resets_at is not None else " with no recorded reset"
    return f"the metered lane is parked on a {getattr(window, 'cause', '')} window{until} — re-probing it is pure burn"


__all__ = ["read_metered_signal"]
