"""Whether a failed run's reason says its conversation ran out or is gone, which decides what a retry resumes."""

import re

from teatree.core.modelkit.session_ids import SERVER_SESSION_ID_RE
from teatree.core.modelkit.task_failure_taxonomy import (
    COMPACTION_BLOCKED_MARKER,
    CONTEXT_EXHAUSTED_MARKER,
    MISSING_CONVERSATION_PHRASE,
    RESULT_ERROR_MARKER,
)

_LOST_SESSION = re.compile(rf"{re.escape(MISSING_CONVERSATION_PHRASE)}:?\s*([\w-]+)")


def exhausted_the_conversation(error: str) -> bool:
    """Whether *error* says the run's own conversation ran out, so a requeue must open a new one.

    Orthogonal to :func:`~teatree.core.modelkit.task_failure_taxonomy.classify_failure`: exhaustion
    markers earn a retry, and this decides what that retry CARRIES.
    Resuming a conversation with no room left re-pays its whole history into the same wall.

    Anchored on the stamped :data:`RESULT_ERROR_MARKER` the runner writes the marker behind,
    never loose in the text: a transient failure whose CLI detail merely QUOTES a marker — a test
    name, a grep line — would otherwise be read as an exhaustion and lose a resume it should keep.
    """
    haystack = error.casefold().strip()
    if not haystack.startswith(RESULT_ERROR_MARKER):
        return False
    stamped = haystack.removeprefix(RESULT_ERROR_MARKER).lstrip()
    return stamped.startswith((COMPACTION_BLOCKED_MARKER, CONTEXT_EXHAUSTED_MARKER))


def lost_conversation_id(error: str) -> str:
    """The session *error* says the CLI refused to resume because its conversation is gone, else ``""``."""
    haystack = error.casefold().strip()
    if not haystack.startswith(RESULT_ERROR_MARKER):
        return ""
    named = _LOST_SESSION.search(haystack)
    return named[1] if named and SERVER_SESSION_ID_RE.match(named[1]) else ""
