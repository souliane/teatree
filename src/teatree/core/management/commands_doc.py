"""The management-commands reference page, rendered from the live Django command registry.

Every command a teatree app owns (the core's and each instance app's) is listed with the first paragraph of its help
and a table of its subcommands; the order is stable so the page is byte-identical on every machine.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass

import click
from django.core.management import get_commands, load_command_class
from typer.main import get_command

logger = logging.getLogger(__name__)

TEATREE_APP_PREFIX = "teatree."
# Helper modules Django registers by file name that are not commands.
_NOT_COMMANDS = frozenset({"owner_action_auth", "tasks_session_view"})


@dataclass(frozen=True, slots=True)
class CommandEntry:
    name: str
    help: str
    subcommands: tuple[tuple[str, str], ...] = ()


def teatree_commands() -> list[CommandEntry]:
    owned = sorted(
        (name, app)
        for name, app in get_commands().items()
        if app.startswith(TEATREE_APP_PREFIX) and name not in _NOT_COMMANDS
    )
    return [entry for name, app in owned if (entry := _introspect(name, app)) is not None]


def _introspect(name: str, app_label: str) -> CommandEntry | None:
    try:
        command = load_command_class(app_label, name)
    except Exception:
        # A command that cannot load under the docs settings is named in the log, never dropped silently.
        logger.warning("skipping management command %r (app %r): failed to import", name, app_label, exc_info=True)
        return None
    typer_app = getattr(command, "typer_app", None)
    if typer_app is None:
        return CommandEntry(name, command.help or "")
    click_app = get_command(typer_app)
    subcommands: tuple[tuple[str, str], ...] = ()
    if isinstance(click_app, click.Group):
        context = click.Context(click_app)
        subcommands = tuple(
            (sub_name, (sub.help or "").strip().split("\n")[0].rstrip(". "))
            for sub_name in click_app.list_commands(context)
            if (sub := click_app.get_command(context, sub_name)) is not None
        )
    return CommandEntry(name, (click_app.help or "").strip(), subcommands)


def render_markdown(commands: Iterable[CommandEntry]) -> str:
    lines = [
        "# Management Commands",
        "",
        "Generated from the live Django management command registry. Edit the command, not this page.",
        "",
    ]
    for entry in commands:
        lines.extend((f"## `{entry.name}`", ""))
        if entry.help:
            lines.extend((entry.help.split("\n\n")[0].replace("\n", " "), ""))
        if entry.subcommands:
            lines.extend(("| Subcommand | Description |", "| --- | --- |"))
            lines.extend(f"| `{name}` | {text.replace('|', '\\|')} |" for name, text in entry.subcommands)
            lines.append("")
    return "\n".join(line.rstrip() for line in lines).rstrip("\n") + "\n"
