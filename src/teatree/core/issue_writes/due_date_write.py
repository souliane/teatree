"""Expediting a ticket writes today as its issue's due date; ending it takes every due label up to today off.

The date is a ``due:YYYY-MM-DD`` label, which both forges carry through the one label write
(:func:`teatree.core.issue_hygiene.label_issue`) and :class:`~teatree.core.intake.queue_order.DueDate` reads back.
"""

from typing import TYPE_CHECKING

from django.apps import apps
from django.utils import timezone

from teatree.core.forge_host_factory import code_host_for_writing
from teatree.core.intake.queue_order import DUE_LABEL_PREFIX, DueDate, issue_due_date_fields
from teatree.core.issue_hygiene import label_issue
from teatree.core.modelkit.due_date import DUE_DATE, DUE_DATE_UNREAD, is_due_now
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket


class ExpediteRefusedError(Exception):
    """The due date cannot be written: no forge issue, or the issue's own date has come and only the forge moves it."""


def expedite(ticket: "Ticket", *, enabled: bool, source: str, by: str) -> bool:
    """Write the due date on the ticket's forge issue and store what the forge says; True when expedited after."""
    if not ticket.issue_url or pr_ref_from_url(ticket.issue_url) is not None:
        msg = f"ticket {ticket.pk} names no forge issue; a merge request takes the due date of the tickets it ships"
        raise ExpediteRefusedError(msg)
    if (host := code_host_for_writing(ticket.issue_url, ticket.overlay)) is None:
        msg = f"no forge write access for {ticket.issue_url}"
        raise ExpediteRefusedError(msg)
    before = is_due_now(ticket)
    today = timezone.localdate()
    if enabled:
        added = (f"{DUE_LABEL_PREFIX}{today.isoformat()}",)
        issue = label_issue(host=host, issue_url=ticket.issue_url, action="expedite", add=added)
    else:
        issue = host.get_issue(ticket.issue_url)
        if (own := DueDate.day(issue.get(DUE_DATE))) is not None and own <= today:
            msg = f"the issue's own due date {own} has come; it changes on the forge"
            raise ExpediteRefusedError(msg)
        due = [text for text in DueDate.labelled(issue) if (day := DueDate.day(text)) is not None and day <= today]
        if due:
            remove = tuple(f"{DUE_LABEL_PREFIX}{text}" for text in due)
            issue = label_issue(host=host, issue_url=ticket.issue_url, action="expedite", remove=remove)
    ticket.merge_extra(set_keys=issue_due_date_fields(issue), pop_keys=[DUE_DATE_UNREAD])
    after = is_due_now(type(ticket).objects.get(pk=ticket.pk))
    changes = apps.get_model("core", "TicketPriorityChange").objects
    latest = changes.filter(ticket=ticket).order_by("-pk").first()
    recorded = (latest.expedited, latest.requested_by) if latest is not None else (before, "")
    # A ticket already due on the forge still records who expedited it: only that makes the merge waiver issuable.
    if after != recorded[0] or (after and recorded[1] != by):
        changes.create(ticket=ticket, expedited=after, source=source, requested_by=by)
    return after
