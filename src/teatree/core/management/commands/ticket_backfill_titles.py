"""Populate missing ticket card descriptions from their linked issue or merge request."""

from collections.abc import Callable

import httpx
from django_typer.management import TyperCommand, command

from teatree.backends.errors import IssueNotFoundError
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.issue_title import MergeRequestTitleUnreadableError, fill_ticket_description
from teatree.core.models import Ticket
from teatree.utils.run import CommandFailedError

#: Forge-layer failures for a single ticket that must not abort the whole sweep:
#: a 404, a forge CLI/API failure, an unresolvable backend, or a request without a title.
_FORGE_ERRORS = (
    httpx.HTTPError,
    IssueNotFoundError,
    CommandFailedError,
    BackendResolutionError,
    MergeRequestTitleUnreadableError,
)


def _backfill_all(*, stdout_write: Callable[[str], object]) -> None:
    filled = 0
    skipped = 0
    for ticket in Ticket.objects.order_by("pk"):
        try:
            written = fill_ticket_description(ticket)
        except _FORGE_ERRORS as exc:
            stdout_write(f"WARN  ticket {ticket.pk}: forge fetch failed — {exc}")
            continue
        if written:
            filled += 1
            stdout_write(f"OK    ticket {ticket.pk}: wrote {', '.join(written)}")
        else:
            skipped += 1
    stdout_write(f"DONE  filled {filled} ticket(s), skipped {skipped}")


class Command(TyperCommand):
    help: str = "Backfill Ticket.extra['issue_title'] from the forge for existing tickets."

    @command(name="backfill")
    def backfill(self) -> None:
        """Fetch and stamp the forge issue title for every ticket missing one."""
        _backfill_all(stdout_write=self.stdout.write)


__all__ = ["Command"]
