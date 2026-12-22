"""Which review thread on the forge carries a nit, found by the marker its post ended with."""

from typing import TYPE_CHECKING

from teatree.core.review.nit_follow_up import NitLaneError
from teatree.utils.forge import note_url

if TYPE_CHECKING:
    from teatree.types import RawAPIDict


def thread_for_marker(threads: list["RawAPIDict"], marker: str, pr_url: str) -> tuple[str, str, bool] | None:
    """The thread id, permalink and resolved state of the thread a note carrying *marker* is in; ``None`` for none."""
    for thread in threads:
        notes = thread.get("notes")
        if not isinstance(notes, list):
            continue
        for note in notes:
            if not isinstance(note, dict) or marker not in str(note.get("body") or ""):
                continue
            thread_id = thread.get("id")
            note_id = note.get("id")
            permalink = note.get("url") or note.get("web_url")
            if not permalink and isinstance(note_id, int):
                permalink = note_url(pr_url, note_id)
            if not isinstance(thread_id, str) or not thread_id or not isinstance(permalink, str) or not permalink:
                message = "Inline NIT has no thread id or permalink"
                raise NitLaneError(message)
            return thread_id, permalink, thread_resolved(thread)
    return None


def thread_resolved(thread: "RawAPIDict") -> bool:
    return thread.get("isResolved") is True or thread.get("resolved") is True
