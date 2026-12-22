"""Stale items an automatic cleanup could remove and still left after its own pass, reported per kind.

A cleanup step reports what it left, never what it kept for a reason (dirty, unpushed, live): those are not
removable, so counting them would hold the check red with nothing able to clear it.
"""

from collections.abc import Sequence
from enum import StrEnum

from teatree.core.factory.report import ReportKind, clear, report
from teatree.core.models.known_issue import KnownIssue

_NAMED = 5


class StaleKind(StrEnum):
    FINISHED_TICKET = "finished-ticket records"
    UNREGISTERED_CHECKOUT = "unregistered checkouts"
    MERGED_BRANCH = "merged branches"
    RESUME_REF = "resume references"


def record_left(kind: StaleKind, left: Sequence[str], *, complete: bool = True) -> None:
    """Report *left* for *kind*; an empty pass clears the report only when it checked everything it covers."""
    if left:
        more = f" and {len(left) - _NAMED} more" if len(left) > _NAMED else ""
        summary = (
            f"{len(left)} {kind} the automatic cleanup could remove are still there after its pass: "
            f"{', '.join(left[:_NAMED])}{more}"
        )
        report(ReportKind.STALE_ITEMS_LEFT, subject=kind.value, summary=summary)
    elif complete:
        clear(ReportKind.STALE_ITEMS_LEFT, subject=kind.value)


def left_after_the_last_pass() -> list[str]:
    return list(
        KnownIssue.objects.open()
        .filter(kind=ReportKind.STALE_ITEMS_LEFT)
        .order_by("fingerprint")
        .values_list("summary", flat=True)
    )


__all__ = ["StaleKind", "left_after_the_last_pass", "record_left"]
