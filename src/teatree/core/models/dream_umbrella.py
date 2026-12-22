"""The ticket row that hosts the dream's pending gaps, found by the issue it stands for and made when missing."""

from django.db import transaction

from teatree.core.models.ticket import Ticket


def umbrella_ticket(umbrella_url: str, *, for_update: bool = False) -> Ticket | None:
    tickets = Ticket.objects.matching_issue(umbrella_url).order_by("pk") if umbrella_url else Ticket.objects.none()
    return (tickets.select_for_update() if for_update else tickets).first()  # select-for-update: caller-atomic


def ensure_umbrella_ticket(umbrella_url: str) -> Ticket | None:
    """The row for *umbrella_url*, created ignored when none exists: a host for gaps, never work the factory starts."""
    if not umbrella_url:
        return None
    with transaction.atomic():
        umbrella, created = Ticket.objects.get_or_create_for_issue(umbrella_url)
        if created:
            umbrella.ignore()
            umbrella.save()
    return umbrella
