"""``manage.py critic_waiver`` — record the owner's waiver of one LLM merge-critic item on a ticket."""

from typing import Annotated

import typer
from django_typer.management import TyperCommand

from teatree.core.models import Ticket
from teatree.ops.models import CriticItemWaiver


class Command(TyperCommand):
    help = "Waive one LLM merge-critic item (test_value or cleanliness) on a ticket; no other check can be waived."

    def handle(
        self,
        ticket: Annotated[int, typer.Argument(help="The ticket's pk.")],
        slug: Annotated[str, typer.Argument(help="The merge-critic item to waive.")],
        approved_by: Annotated[str, typer.Option(help="The owner who waives it; an agent identity is refused.")],
        why: Annotated[str, typer.Option(help="Why the item does not apply to this ticket.")],
    ) -> None:
        waiver = CriticItemWaiver.grant(
            ticket=Ticket.objects.get(pk=ticket), slug=slug, approved_by=approved_by, why=why
        )
        self.stdout.write(f"waived {waiver.slug} on ticket {ticket} for {waiver.approved_by}")
