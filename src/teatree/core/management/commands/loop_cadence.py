"""``manage.py loop_cadence set <loop> <seconds>`` — a loop's period through the same seam the dashboard writes."""

from typing import Annotated

import typer
from django.core.management import CommandError
from django_typer.management import TyperCommand, command, initialize

from teatree.loops.loop_cadence_editing import CadenceEditError, set_loop_cadence


class Command(TyperCommand):
    help = "Set a loop's period, validated like the dashboard's cadence form (60s grid, self-gated maximum)."

    @initialize()
    def init(self) -> None:
        """``loop_cadence`` group root."""

    @command(name="set")
    def set_period(
        self,
        name: Annotated[str, typer.Argument(help="Loop name, as `t3 loop list` shows it.")],
        seconds: Annotated[int, typer.Argument(help="The interval in seconds; a multiple of 60.")],
    ) -> None:
        try:
            landed = set_loop_cadence(name, delay_seconds=seconds)
        except CadenceEditError as refused:
            raise CommandError(str(refused)) from refused
        self.stdout.write(f"{landed.name}: every {landed.delay_seconds}s")
