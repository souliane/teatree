"""``t3 hook``: run teatree's portable repo-quality gates by name in any repository.

A consuming repository pins teatree's root ``.pre-commit-hooks.yaml``, or writes a ``repo: local`` hook whose entry
is ``t3 hook run <name>``; either way it needs no launcher code. The hook's exit code passes through unchanged, and
a name that is not portable is refused with the list of portable names.
"""

from typing import Annotated

import typer

from teatree.hooks.portable import PORTABLE_HOOKS, UnknownHookError, run_hook

hook_app = typer.Typer(
    name="hook",
    no_args_is_help=True,
    help="Run teatree's portable repo-quality hooks in any repository.",
)


def _print_available(*, err: bool = False) -> None:
    typer.echo("Available portable hooks:", err=err)
    width = max(len(name) for name in PORTABLE_HOOKS)
    for hook in PORTABLE_HOOKS.values():
        typer.echo(f"  {hook.name.ljust(width)}  {hook.summary}", err=err)


@hook_app.command("list")
def list_hooks() -> None:
    """List the portable hook names ``t3 hook run`` resolves."""
    _print_available()


@hook_app.command(
    "run",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    add_help_option=False,
)
def run(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Portable hook name, e.g. check_module_health.")],
) -> None:
    """Run the portable hook ``name``; extra arguments pass through (e.g. ``--from-ref``)."""
    try:
        code = run_hook(name, ctx.args)
    except UnknownHookError:
        typer.echo(f"t3 hook run: '{name}' is not a portable hook.", err=True)
        _print_available(err=True)
        raise typer.Exit(2) from None
    raise typer.Exit(code)
