"""``t3 <overlay> landing_round start`` — land the oldest ready requests of the factory's own repository together.

The members are merged in order, never rebased, onto a carrier branch cut from the target's tip; the carrier is pushed
and opened, and its live ``Carries:`` line freezes the members. Only an admin at a terminal or the coordinator's run
starts or settles a round.
"""

from contextlib import suppress
from typing import Annotated

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.core.coordinator_turn import is_resident_coordinator
from teatree.core.intake.interactive_operator import interactive_operator
from teatree.core.management.commands._landing_round_start import ROUND_REFUSALS, start_landing_round
from teatree.core.merge.landing_round_settle import settle_rounds
from teatree.core.models import Task
from teatree.core.models.errors import StartNotApprovedError


def refused_caller() -> str:
    """Why this caller may not land a round; empty for an admin at a terminal or the coordinator's run."""
    if (task := Task.objects.task_of_this_run()) is not None:
        return "" if is_resident_coordinator(task) else f"run task #{task.pk} is not the coordinator"
    if unresolved := Task.objects.unresolved_run_task(task):
        return unresolved
    with suppress(StartNotApprovedError):
        if interactive_operator():
            return ""
    return "the caller is no admin at a terminal"


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """``t3 <overlay> landing_round`` group root."""
        if refusal := refused_caller():
            self.stderr.write(f"No landing round: only an admin or the coordinator lands one; {refusal}.")
            raise SystemExit(1)

    @command()
    def start(
        self,
        leave_out: Annotated[
            list[int] | None, typer.Option("--leave-out", help="A request number to keep out of the round; repeatable.")
        ] = None,
    ) -> None:
        """Land the oldest ready requests of the factory's own repository together, through one carrier request."""
        try:
            landed = start_landing_round(leave_out=frozenset(leave_out or ()))
        except ROUND_REFUSALS as refused:
            self.stderr.write(f"No landing round: {refused}.")
            raise SystemExit(1) from refused
        self.stdout.write(landed.render())

    @command()
    def settle(self) -> None:
        """Settle every round still carrying members: its combined checks, a member at fault, the merged target."""
        try:
            lines = settle_rounds()
        except ROUND_REFUSALS as refused:
            self.stderr.write(f"A landing round was not settled: {refused}.")
            raise SystemExit(1) from refused
        self.stdout.write("\n".join(lines) or "No landing round carries members.")
