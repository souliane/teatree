"""The words people read for the factory's own review; stored and wired names keep the old spelling."""

from teatree.core.models.ticket import Ticket

CODE_REVIEW = "code review"
NOTE_LABEL = CODE_REVIEW.capitalize()
LEGACY_NOTE_LABEL = "Self-review"
#: The name inside a posted note's hidden marker; stored on the forge, so it keeps its shipped spelling.
NOTE_MARKER = "self-review"
#: How a merge says it waits for that note, read back by the sweep's board row.
NOTE_WAIT = "waits for its code review note"
SMOKE_CHECK_ID = "code-review"
LEGACY_SMOKE_CHECK_ID = "self-review"
_SHOWN_STATE_LABELS = {Ticket.State.SELF_REVIEWED: "Code-reviewed"}


def note_headline(verdict: str, head: str, *, label: str = NOTE_LABEL) -> str:
    return f"**{label}: {verdict}** at `{head[:12]}`"


def ticket_state_label(state: str) -> str:
    return _SHOWN_STATE_LABELS.get(state) or Ticket.State(state).label
