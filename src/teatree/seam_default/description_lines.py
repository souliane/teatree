"""The lines added to every merge request description the overlay finalizes."""

from teatree.core.models import Ticket
from teatree.started_tickets.ci_definition import changed_files


def finalize_description(description: str, *, ticket: Ticket, repo: str) -> str:
    del repo
    if not (files := changed_files(ticket)):
        return description
    line = f"This branch changes the CI definition file(s) {', '.join(files)}."
    return description if line in description else f"{description.rstrip()}\n\n{line}"
