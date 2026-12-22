"""A red default branch gets one repair task per red head, through the loop's correction-ticket home."""

import logging
from collections.abc import Iterable

from teatree.auto_tickets import AutoSource
from teatree.core.factory.phase_task_mint import has_open_work
from teatree.core.intake.ticket_kind_classification import TicketOrigin, classify_ticket_kind
from teatree.core.models import Task, Ticket
from teatree.loop.persistence import AutoCreationRefusedError, get_or_create_ticket

logger = logging.getLogger(__name__)

_SCHEME = "default-branch-red://"


def queue_default_branch_repair(*, slug: str, overlay: str, head: str, failing: Iterable[str]) -> Task | None:
    """Queue the repair of *slug*'s default branch at *head*, unless that head has one or a repair is still open."""
    if not head:
        return None
    prefix = f"{_SCHEME}{slug}/"
    if any(has_open_work(ticket, phase="coding") for ticket in Ticket.objects.filter(issue_url__startswith=prefix)):
        return None
    checks = ", ".join(sorted(failing))
    try:
        ticket, created = get_or_create_ticket(
            f"{prefix}{head}",
            role=Ticket.Role.AUTHOR,
            overlay=overlay,
            source=AutoSource.CORRECTION,
            extra={"repo_slug": slug, "red_head": head, "failing_checks": checks},
            kind=classify_ticket_kind(origin=TicketOrigin.CORRECTION),
        )
    except AutoCreationRefusedError:
        logger.info("default branch of %s is red at %s; no repair ticket is opened on this instance", slug, head)
        return None
    if not created and ticket.tasks.exists():
        return None
    from teatree.core.intake.untrusted_fence import verbatim_fencing

    failing_checks = verbatim_fencing().fence("failing checks of the default branch", checks)
    return ticket.schedule_implementing(
        "coding",
        reason=(
            f"The default branch of {slug} is red at {head}. Find what broke it there and fix it in one pull request.\n"
            f"The failing checks the forge reports:\n{failing_checks}"
        ),
    )
