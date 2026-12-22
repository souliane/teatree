"""Advisory scan of every reviewed ticket awaiting shipping evidence."""

import typer
from django.db import DatabaseError
from django.utils.module_loading import import_string


def check_shipping_holds() -> bool:
    from teatree.core.models.shipping_hold import held_author_tickets, shipping_hold_of

    try:
        for wait in import_string("teatree.core.factory.merge_backlog.long_merge_waits")():
            typer.echo(f"WARN  {wait}")
    except (DatabaseError, RuntimeError) as exc:
        typer.echo(f"WARN  Merge-wait scan UNVERIFIED: {exc!r}")
    try:
        for ticket in held_author_tickets().order_by("pk"):
            reason = (shipping_hold_of(ticket) or {}).get("reason", "unknown")
            typer.echo(f"WARN  ticket {ticket.pk}: shipping held — {reason}")
    except (DatabaseError, RuntimeError) as exc:
        typer.echo(f"WARN  Shipping-hold scan UNVERIFIED: {exc!r}")
    return True
