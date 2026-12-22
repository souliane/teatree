"""The owner's voice: the one reader of the voice file that every run writing in their name is briefed with."""

from pathlib import Path
from typing import TYPE_CHECKING

from teatree.config import get_effective_settings
from teatree.config.phase_names import normalize_phase

if TYPE_CHECKING:
    from teatree.core.models import Task

#: Phases whose run writes in the owner's name: their reply, a merge request's title and description, a colleague
#: review.
_WRITING_PHASES = frozenset({"answering", "shipping", "reviewing"})


class OwnerVoiceUnreadableError(RuntimeError):
    pass


def writes_in_owner_name(task: "Task") -> bool:
    phase = normalize_phase(task.phase)
    if phase == "reviewing":
        return task.ticket.role == task.ticket.Role.REVIEWER
    return phase in _WRITING_PHASES


def owner_voice_lines(task: "Task") -> tuple[str, ...]:
    """The voice file's text for a run that writes in the owner's name; ``()`` for any other run or with none set."""
    if not writes_in_owner_name(task):
        return ()
    configured = get_effective_settings(task.ticket.overlay or None).owner_voice_file
    if not configured:
        return ()
    try:
        voice = Path(configured).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        msg = f"the owner's voice file {configured} cannot be read ({exc.strerror or type(exc).__name__})"
        raise OwnerVoiceUnreadableError(msg) from exc
    if not voice:
        msg = f"the owner's voice file {configured} is empty"
        raise OwnerVoiceUnreadableError(msg)
    return ("", "THE OWNER'S VOICE: everything you write in the owner's name follows this voice file.", voice)


def owner_voice_refusal(task: "Task") -> str | None:
    try:
        owner_voice_lines(task)
    except OwnerVoiceUnreadableError as exc:
        return f"{exc}; nothing is written in the owner's name without it"
    return None
