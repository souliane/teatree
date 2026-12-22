"""Read, list and write secrets through the secret store; read them for pipes and child processes."""

import re
import sys
from typing import Annotated, NoReturn

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.config.credential_pass_key import validate_pass_key_entry
from teatree.core.sealed.references import referenced_entry_names
from teatree.utils.env import environ
from teatree.utils.run import run_streamed
from teatree.utils.secrets import (
    SecretNotFoundError,
    SecretStoreError,
    pass_entry_names,
    read_pass,
    read_pass_required,
    remove_pass,
    write_pass,
)

_ENV_ASSIGNMENT = re.compile(r"^(?P<variable>[A-Za-z_][A-Za-z0-9_]*)=(?P<entry>.+)$")
EXIT_ABSENT = 1
EXIT_UNREADABLE = 2
EXIT_TERMINAL = 3


def _refuse(message: str, code: int) -> NoReturn:
    typer.echo(message, err=True)
    raise SystemExit(code)


def _entry_name(name: str) -> str:
    try:
        return validate_pass_key_entry(name)
    except ValueError as exc:
        _refuse(str(exc), EXIT_ABSENT)


def _read_active(name: str) -> str:
    try:
        return read_pass_required(name)
    except SecretNotFoundError as exc:
        _refuse(str(exc), EXIT_ABSENT)
    except SecretStoreError as exc:
        _refuse(str(exc), EXIT_UNREADABLE)


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        pass

    @command()
    def ls(self, prefix: Annotated[str, typer.Argument(help="The folder to list, e.g. anthropic.")] = "") -> None:
        """List the entry names directly under PREFIX without reading a value."""
        for name in sorted(pass_entry_names(prefix)):
            typer.echo(name)

    @command(name="set")
    def store_value(self, name: Annotated[str, typer.Argument(help="Entry name.")] = "") -> None:
        """Write a value read from stdin (or a hidden prompt) under NAME; a store that holds no such name refuses."""
        entry = _entry_name(name)
        raw = typer.prompt("Value", hide_input=True) if sys.stdin.isatty() else sys.stdin.read()
        value = raw.removesuffix("\n")
        if not value.strip():
            _refuse(f"refusing to store an empty value under {entry!r}", EXIT_ABSENT)
        try:
            write_pass(entry, value)
        except SecretStoreError as exc:
            _refuse(str(exc), EXIT_UNREADABLE)
        typer.echo(f"stored {entry}")

    @command()
    def rm(self, name: Annotated[str, typer.Argument(help="Entry name.")] = "") -> None:
        """Remove NAME from the secret store."""
        entry = _entry_name(name)
        try:
            removed = remove_pass(entry)
        except SecretStoreError as exc:
            _refuse(str(exc), EXIT_UNREADABLE)
        if not removed:
            _refuse(f"{entry} is not in the secret store", EXIT_ABSENT)
        typer.echo(f"removed {entry}")

    @command()
    def verify(self) -> None:
        """Print ok|absent|unreadable per referenced entry, never a value; exit 1 if any is unreadable."""
        unreadable = False
        for name in sorted(referenced_entry_names()):
            try:
                status = "ok" if read_pass(name) else "absent"
            except SecretStoreError:
                status = "unreadable"
                unreadable = True
            typer.echo(f"{status}\t{name}")
        if unreadable:
            raise SystemExit(1)

    @command()
    def get(self, name: Annotated[str, typer.Argument(help="Entry name.")] = "") -> None:
        """Print the first line of NAME from the active store; exit 1 absent, 2 unreadable, 3 on a terminal."""
        entry = _entry_name(name)
        if sys.stdout.isatty():
            _refuse(
                f'refusing to print a secret to a terminal; capture it: VAR="$(t3 <overlay> secrets get {entry})"',
                EXIT_TERMINAL,
            )
        typer.echo(_read_active(entry))

    @command(name="exec")
    def run_with_secrets(
        self,
        command: Annotated[list[str] | None, typer.Argument(help="Command to run after --.")] = None,
        env: Annotated[list[str] | None, typer.Option("--env", help="VAR=<entry name>; repeatable.")] = None,
    ) -> None:
        """Run COMMAND with each --env VAR=<entry> value in the child's environment only."""
        if not command:
            _refuse("secrets exec needs a command after --", EXIT_ABSENT)
        environment = dict(environ())
        for assignment in env or []:
            match = _ENV_ASSIGNMENT.match(assignment)
            if match is None:
                _refuse(f"--env takes VAR=<entry name>, not {assignment!r}", EXIT_ABSENT)
            environment[match["variable"]] = _read_active(_entry_name(match["entry"]))
        raise SystemExit(run_streamed(command, env=environment, check=False))
