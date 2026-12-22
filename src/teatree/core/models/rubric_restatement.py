"""What a rubric restatement dropped: the ledger rows and the notice that puts them in front of the owner."""

from typing import TYPE_CHECKING

from django.utils import timezone

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.models.rubric import RubricCriterion
    from teatree.core.models.ticket import Ticket


def dropped_rows(criteria: "QuerySet[RubricCriterion]", kept: list[str]) -> list[dict[str, str]]:
    """Each existing row whose text is absent from *kept*: its text, its grade and when it was dropped."""
    when = timezone.now().isoformat()
    return [
        {"text": text, "status": status, "dropped_at": when}
        for text, status in criteria.exclude(text__in=kept).values_list("text", "status")
    ]


def restatement_notice(ticket: "Ticket", dropped: list[dict[str, str]]) -> str:
    rows = "; ".join(f"[{row['status']}] {row['text']}" for row in dropped)
    return (
        f"Ticket {ticket.ticket_number or ticket.pk}: the rubric was restated and {len(dropped)} row(s) were dropped, "
        f"so they no longer gate the merge: {rows}. Resolve once the restated scope is confirmed to be the real one."
    )
