"""The carried testing failures a reviewing brief shows near its top."""

from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.testing_findings import FINDINGS_HEADER, TESTING_FINDINGS_KEY, findings_text
from teatree.core.models import Task


def carried_findings_lines(task: Task) -> tuple[str, ...]:
    """The ticket's carried testing failures for a reviewing task; none for any other phase."""
    from teatree.core.overlay_loader import get_all_overlays

    if normalize_phase(task.phase) != "reviewing":
        return ()
    ticket = gated_ticket_for_review_task(task) or task.ticket
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    text = findings_text(extra.get(TESTING_FINDINGS_KEY))
    if not text:
        return ()
    fences = (overlay.untrusted_text for overlay in get_all_overlays().values())
    untrusted = next(filter(None, fences), None)
    return ("", FINDINGS_HEADER, text if untrusted is None else untrusted.fence("testing findings", text))
