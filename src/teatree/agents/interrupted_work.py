"""Hand the checkout of a run that ended, whatever way it ended, to the overlay that keeps its work on a remote.

Called while the run still holds its checkout, so the work is handed over before anything else may take it.
"""

import logging

from django.core.exceptions import ImproperlyConfigured

from teatree.core.models import Task, TaskAttempt

logger = logging.getLogger(__name__)


def newest_attempt_pk(task: Task) -> int:
    return task.attempts.order_by("-pk").values_list("pk", flat=True).first() or 0


def hand_over_checkout_work(task: Task, *, attempt: TaskAttempt | None = None) -> bool:
    """Ask the overlay to keep this task's checkouts and push their branch; never masks the run."""
    from teatree.core.overlay_loader import get_all_overlays

    try:
        hooks = (overlay.keep_interrupted_work for overlay in get_all_overlays().values())
        hook = next(filter(None, hooks), None)
        return bool(hook is not None and hook(task, attempt=attempt))
    except ImproperlyConfigured:
        logger.warning("Task %s: the overlay registry is unreadable; its committed work was not handed over", task.pk)
    except Exception:
        logger.exception("Task %s: handing over the committed work of a run failed", task.pk)
    return False


def keep_interrupted_work(task: Task, *, after_attempt: int) -> None:
    latest = None
    try:
        latest = task.attempts.filter(pk__gt=after_attempt).order_by("-pk").first()
    except Exception:
        logger.exception("Task %s: reading how the run ended failed; the kept ref names no attempt", task.pk)
    hand_over_checkout_work(task, attempt=latest)
