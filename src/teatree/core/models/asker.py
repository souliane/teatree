"""Who a coordinating turn answers: the one place its context records the asker, and the reads of that record."""

from collections.abc import Mapping

from teatree.core.models.types import SlackAnswerContext
from teatree.types import AskerLevel


def asker_stamp(level: object, sender: str = "") -> SlackAnswerContext:
    """The one place a coordinating task's context records who asks; a task without it gets a read-only run."""
    return {"asker_level": str(level), **({"asker_id": sender} if sender else {})}


def asker_is_admin(context: Mapping[str, object]) -> bool:
    """Whether the turn's recorded asker is an admin; a missing or unrecognised level is not."""
    return context.get("asker_level") == AskerLevel.ADMIN


def same_admin(earlier: SlackAnswerContext, current: SlackAnswerContext) -> bool:
    """Whether both turns answered one admin, by the identity each recorded; a turn that recorded none never does."""
    sender = current.get("asker_id")
    return bool(sender) and earlier.get("asker_id") == sender and asker_is_admin(earlier) and asker_is_admin(current)
