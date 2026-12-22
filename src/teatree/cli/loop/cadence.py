"""``t3 loop cadence set <loop> <seconds>`` — delegates to the ``loop_cadence`` management command."""

from typing import Annotated

import typer

from teatree.utils.django_bootstrap import ensure_django


def register(loop_app: typer.Typer) -> None:
    cadence_app = typer.Typer(name="cadence", no_args_is_help=True, help="How often each loop runs.")

    @cadence_app.command("set")
    def set_command(
        name: Annotated[str, typer.Argument(help="Loop name, as `t3 loop list` shows it.")],
        seconds: Annotated[int, typer.Argument(help="The interval in seconds; a multiple of 60.")],
    ) -> None:
        """Set a loop's period, validated like the dashboard's cadence form."""
        ensure_django()
        from django.core.management import CommandError, call_command

        try:
            call_command("loop_cadence", "set", name, str(seconds))
        except CommandError as refused:
            typer.echo(str(refused), err=True)
            raise typer.Exit(code=1) from refused

    loop_app.add_typer(cadence_app, name="cadence")


__all__ = ["register"]
