"""``t3 loop preset {list,show,use,auto,create,edit,apply-shipped,delete}`` — the preset control surface.

Thin typer verbs that delegate to the ``loop_preset`` Django management command
(the ``cli.loop.state`` pattern — anything touching the ORM is a management
command, not a plain typer command). :func:`register` attaches the ``preset``
subgroup onto the shared ``loop_app``.
"""

from dataclasses import dataclass
from typing import Annotated

import typer

from teatree.utils.django_bootstrap import ensure_django


def _delegate(*args: str, json_output: bool = False) -> None:
    ensure_django()
    from django.core.management import call_command

    kwargs: dict[str, bool] = {"json_output": True} if json_output else {}
    try:
        call_command("loop_preset", *args, **kwargs)
    except SystemExit as exc:
        raise typer.Exit(code=int(exc.code) if isinstance(exc.code, int) else 1) from exc


def register(loop_app: typer.Typer) -> None:
    """Attach the ``preset`` subgroup (list/show/use/auto/create/edit/apply-shipped/delete) onto loop_app."""
    preset_app = typer.Typer(name="preset", no_args_is_help=True, help="Named loop-state presets — mode switching.")

    @preset_app.command("list")
    def list_command(*, json_output: Annotated[bool, typer.Option("--json")] = False) -> None:
        """List every preset with its scope, entry count, and ACTIVE marker."""
        _delegate("list", json_output=json_output)

    @preset_app.command("show")
    def show_command(
        name: Annotated[str, typer.Argument()] = "",
        *,
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Show a preset, or (no arg) the active preset + WHY + per-loop verdict table."""
        args = ["show", name] if name else ["show"]
        _delegate(*args, json_output=json_output)

    @preset_app.command("use")
    def use_command(
        name: Annotated[str, typer.Argument()],
        *,
        lift_by: Annotated[
            str, typer.Option("--lift-by", help="When you expect to lift it (2h/30m/1d or ISO-8601) — advisory.")
        ] = "",
        reason: Annotated[str, typer.Option("--reason", help="Why this posture is in force. Required.")] = "",
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Activate a preset as the manual override — it holds until someone clears it."""
        _delegate(*_use_args(name, lift_by=lift_by, reason=reason), json_output=json_output)

    @preset_app.command("auto")
    def auto_command(
        *,
        user_id: Annotated[str, typer.Option("--user-id", help="Slack user id for the backlog drain.")] = "",
        overlay: Annotated[str, typer.Option("--overlay", help="Overlay name for the drain's bot routing.")] = "",
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Clear the manual override so the active schedule / default mode decides again."""
        _delegate("auto", *_drain_args(user_id, overlay), json_output=json_output)

    @preset_app.command("create")
    def create_command(
        name: Annotated[str, typer.Argument()],
        *,
        set_: Annotated[list[str], typer.Option("--set", help="<loop>=on|off (repeatable).")] = [],  # noqa: B006 — typer Option default — idiomatic mutable default for a repeatable flag
        description: Annotated[str, typer.Option("--description")] = "",
        scope: Annotated[str, typer.Option("--scope")] = "",
    ) -> None:
        """Create a preset from ``--set`` entries and an optional overlay scope."""
        _delegate(*_edit_args("create", name, _EditFields(set_, description, scope)))

    @preset_app.command("edit")
    def edit_command(
        name: Annotated[str, typer.Argument()],
        *,
        set_: Annotated[list[str], typer.Option("--set", help="<loop>=on|off|inherit (repeatable).")] = [],  # noqa: B006 — typer Option default — idiomatic mutable default for a repeatable flag
        action: Annotated[list[str], typer.Option("--action", help="<colleague action>=allow|hold (repeatable).")] = [],  # noqa: B006 — typer Option default — idiomatic mutable default for a repeatable flag
        description: Annotated[str, typer.Option("--description")] = "",
        scope: Annotated[str, typer.Option("--scope")] = "",
    ) -> None:
        """Edit a preset's entries / colleague-action allow-list / description / scope in place."""
        _delegate(*_edit_args("edit", name, _EditFields(set_, description, scope)), *_action_args(action))

    @preset_app.command("apply-shipped")
    def apply_shipped_command(
        names: Annotated[list[str] | None, typer.Argument(help="Presets to set; default every shipped preset.")] = None,
        *,
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Report what would change; write nothing.")] = False,
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Set presets to what defaults.toml ships for them; a second run changes nothing."""
        _delegate("apply-shipped", *(names or []), *(["--dry-run"] if dry_run else []), json_output=json_output)

    @preset_app.command("delete")
    def delete_command(
        name: Annotated[str, typer.Argument()],
        *,
        confirm: Annotated[
            str, typer.Option("--confirm", help="Typed phrase `stop-<name>`; required for a shipped preset.")
        ] = "",
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Delete a preset — refused while a slot/override/setting names it; shipped needs ``--confirm``."""
        args = ["delete", name] + (["--confirm", confirm] if confirm else [])
        _delegate(*args, json_output=json_output)

    loop_app.add_typer(preset_app, name="preset")


def _drain_args(user_id: str, overlay: str) -> list[str]:
    """The optional Slack-drain routing flags, omitted when unset (config decides)."""
    args: list[str] = []
    if user_id:
        args += ["--user-id", user_id]
    if overlay:
        args += ["--overlay", overlay]
    return args


def _use_args(name: str, *, lift_by: str, reason: str) -> list[str]:
    args = ["use", name]
    if lift_by:
        args += ["--lift-by", lift_by]
    if reason:
        args += ["--reason", reason]
    return args


@dataclass(frozen=True, slots=True)
class _EditFields:
    """The create/edit CLI flags (`--set`/`--description`/`--scope`) bundled for passthrough."""

    set_: list[str]
    description: str
    scope: str


def _action_args(edits: list[str]) -> list[str]:
    return [arg for edit in edits for arg in ("--action", edit)]


def _edit_args(verb: str, name: str, fields: _EditFields) -> list[str]:
    args = [verb, name]
    for entry in fields.set_:
        args += ["--set", entry]
    if fields.description:
        args += ["--description", fields.description]
    if fields.scope:
        args += ["--scope", fields.scope]
    return args


__all__ = ["register"]
