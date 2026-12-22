"""``t3 loops`` — DB-configured autonomous loops.

``t3 loops list`` prints the loops from the DB (read-only). ``t3 loops audit`` answers the
question the DB alone cannot: which shipped loops, presets and schedules are
missing, disabled, not ticking, or running a value that no longer matches the one
``defaults.toml`` ships — sourced from the shipped seed tables, so a deleted row
is visible at all. ``t3 loops delete`` is the audited removal seam its typed confirm gates.
The per-loop tick is the ``loops_tick --loop <name>`` management command the Kubernetes worker's
self-rescheduling loop-timer chain drives (:mod:`teatree.loops.timer_chains`); no ``t3``
command runs it. Per-loop management — add / edit / enable / disable —
is via ``t3 loop resume`` / ``t3 loop disable`` + the Django admin (``Loop`` rows: name /
prompt / delay / enabled). ORM access lives in the ``loops_list`` management command,
not a plain typer command.
"""

import typer

from teatree.utils.django_bootstrap import ensure_django

loops_app = typer.Typer(
    name="loops",
    no_args_is_help=True,
    help="Manage DB-configured autonomous loops.",
)


@loops_app.callback()
def _loops() -> None:
    """Keep ``loops`` a command group (one subcommand would otherwise collapse to single-command)."""


@loops_app.command("list")
def list_command(
    *,
    json_output: bool = typer.Option(False, "--json", help="Emit the loops as JSON."),
    by_cost: bool = typer.Option(False, "--by-cost", help="Rank by the share of one core the idle ticks take."),
) -> None:
    """List DB-configured autonomous loops: name, enabled, delay, last run, next due, idle tick cost.

    Read-only: it reads the ``Loop`` table and prints it — never ticks, marks a
    run, or mutates a row.
    """
    ensure_django()

    from django.core.management import call_command

    kwargs = {key: True for key, flag in (("json_output", json_output), ("by_cost", by_cost)) if flag}
    call_command("loops_list", **kwargs)


@loops_app.command("audit")
def audit_command(
    *,
    json_output: bool = typer.Option(False, "--json", help="Emit the findings as JSON."),
) -> None:
    """Report every shipped loop/preset/schedule missing, disabled, not ticking, or diverged.

    Sources the expected set from the shipped seed tables rather than the DB, so a row
    somebody deleted is visible at all. Exits NON-ZERO when any finding is a fault; a
    deliberate operator choice (a shipped-off loop, an inactive calendar, a mask or calendar
    edited away from what ships) is a note, reported and never rewritten.
    """
    ensure_django()

    from django.core.management import call_command

    kwargs: dict[str, bool] = {"json_output": True} if json_output else {}
    try:
        call_command("shipped_seed", "audit", **kwargs)
    except SystemExit as exc:
        raise typer.Exit(code=int(exc.code) if isinstance(exc.code, int) else 1) from exc


@loops_app.command("delete")
def delete_command(
    name: str = typer.Argument(..., help="Loop to delete."),
    *,
    confirm: str = typer.Option("", "--confirm", help="Typed phrase `stop-<name>`; required for a shipped loop."),
    json_output: bool = typer.Option(False, "--json", help="Emit the result as JSON."),
) -> None:
    """Delete a loop row — a loop that ships by default needs ``--confirm stop-<name>``.

    Soft protection, not prohibition: the phrase names what stops happening, and the
    refusal quotes the shipped description so an unclear operator learns rather than
    just being blocked. `t3 setup` recreates a deleted shipped loop.
    """
    _delegate_delete("delete-loop", name, confirm=confirm, json_output=json_output)


def _delegate_delete(subcommand: str, name: str, *, confirm: str, json_output: bool) -> None:
    """Call ``shipped_seed <subcommand>``; map its ``SystemExit`` onto the typer exit code."""
    ensure_django()

    from django.core.management import call_command

    args = ["shipped_seed", subcommand, name]
    kwargs: dict[str, str | bool] = {}
    if confirm:
        kwargs["confirm"] = confirm
    if json_output:
        kwargs["json_output"] = True
    try:
        call_command(*args, **kwargs)
    except SystemExit as exc:
        raise typer.Exit(code=int(exc.code) if isinstance(exc.code, int) else 1) from exc


__all__ = ["loops_app"]
