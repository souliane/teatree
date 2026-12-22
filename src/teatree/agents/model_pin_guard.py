"""Refuse a dispatch whose resolved model is not pinned, and tell the owner once.

Every route's resolved model is judged (see :func:`effective_model`). The refusal happens before the harness opens,
so no turn is billed and the task records the reason. One waiting item per distinct violation reaches the owner, so a
route that fails every task is a single line rather than a flood.
"""

import logging

from django.db import DatabaseError

from teatree.config.model_pin import pin_violation
from teatree.core.models.waiting_item import WaitingItem

logger = logging.getLogger(__name__)


def effective_model(dispatch: object) -> str | None:
    """The model a dispatch will run on: the route's own model, else the spawn selection's resolved one.

    Skill routes name their model on the dispatch; every other route resolves it from the tier, phase, skill-floor and
    honesty settings into the spawn selection, so judging only the first leaves four of the five paths unchecked.
    """
    if model := getattr(dispatch, "model", None):
        return str(model)
    selection = getattr(dispatch, "spawn_selection", None)
    return getattr(selection, "model", None)


def model_pin_refusal(model: str | None) -> str | None:
    """The refusal for a task that would run on *model*, or ``None`` when the model is pinned."""
    reason = pin_violation(model)
    if reason is None:
        return None
    _alert_once(
        f"Model pin: tasks are refused because the route resolves to {reason}. Fix the tier or phase model setting."
    )
    return f"model pin: {reason}. The task was refused before any turn was billed."


def _alert_once(text: str) -> None:
    try:
        if not WaitingItem.objects.open().filter(text=text).exists():
            WaitingItem.objects.add(text)
    except DatabaseError:
        logger.exception("model pin: the owner alert could not be recorded")
