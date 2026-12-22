"""Actionable refusal messages for the ``ticket transition`` direct-CLI driver.

Factored out of the ``ticket`` command so the (cap-bound) ``ticket.py`` god-module
keeps shrinking. These mirror FSM conditions the workflow / lifecycle paths also
consult, so the direct-CLI driver surfaces a fix-it message instead of a generic
``not allowed``.
"""

from teatree.core.intake.interactive_operator import acting_operator
from teatree.core.management.commands._transition_names import REASON_RECORDERS, RECORDS_WHO_AND_WHY
from teatree.core.models import Ticket


def review_context_refusal(ticket: Ticket, transition_name: str) -> str:
    """Actionable refusal when a `review` verdict lacks recorded context, else ``""``.

    Mirrors the ``review_context_satisfied`` FSM condition the workflow path
    (``Task.complete()``) and the lifecycle ``reviewing``-phase path also consult,
    so the direct-CLI review driver gets a fix-it message instead of a generic
    "not allowed".
    """
    if transition_name != "review" or ticket.review_context_satisfied():
        return ""
    return (
        f"Transition 'review' refused: no referenced-context "
        f"retrieval is recorded for ticket {ticket.pk}. Fetch the work item from its source, follow "
        f"its links, download + analyze the referenced documents, then `t3 <overlay> lifecycle "
        f"record-review-context {ticket.pk} --work-item <url> --documents <urls> "
        f"--analysis <how-checked>` and retry."
    )


def reason_refusal(transition_name: str, reason: str) -> str:
    """Refuse a hold given no reason, and a reason the transition would not record; ``""`` when neither."""
    if transition_name in RECORDS_WHO_AND_WHY:
        return "" if reason.strip() else f"Transition '{transition_name}' refused: --reason must say why."
    return (
        f"Transition '{transition_name}' refused: only {REASON_RECORDERS} records --reason." if reason.strip() else ""
    )


def who_and_why(transition_name: str, reason: str) -> dict[str, str]:
    """The reason and the acting operator a transition records, ``{}`` for one that records neither."""
    return {"reason": reason.strip(), "by": acting_operator()} if transition_name in RECORDS_WHO_AND_WHY else {}
