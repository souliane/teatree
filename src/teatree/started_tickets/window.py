"""Run a write inside core's re-dispatch window: a refusal or a failure becomes the result, never an exception."""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext

from teatree.core.managers_task_claim import redispatch_window
from teatree.core.models.errors import InvalidTransitionError

logger = logging.getLogger(__name__)


def run_in_window[T](
    act: Callable[[], T],
    fallback: Callable[[str], T],
    failure: str,
    subject: int,
    *,
    preflight: AbstractContextManager[None] | None = None,
) -> T:
    """*act* in the window; a refusal or an error is told to *fallback* as text, after the transaction has unwound."""
    try:
        with preflight or nullcontext(), redispatch_window() as refusal:
            if refusal:
                return fallback(f"none: claims are not admitted ({refusal})")
            return act()
    except InvalidTransitionError as held:
        # A transition the ticket is not ready for is a wait, not a fault.
        logger.warning("%s: %s", failure % subject, held)
        return fallback(error_action(held))
    except Exception as exc:
        logger.exception(failure, subject)
        return fallback(error_action(exc))


def failure_text(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def error_action(exc: Exception) -> str:
    return f"error: {failure_text(exc)}"
