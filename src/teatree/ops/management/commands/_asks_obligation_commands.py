"""``t3 teatree asks raise`` — the session verb that raises an obligation on the work ledger."""

from typing import Annotated

import typer
from django.core.management.base import CommandError
from django.utils import timezone
from django_typer.management import TyperCommand, command

from teatree.hooks._shell_lexer import split_words
from teatree.ops.models.owner_ask import OwnerAskError
from teatree.owner_asks import snapshot
from teatree.owner_asks.conditions import CONDITIONS, Args
from teatree.owner_asks.obligations import SessionDeferral, raise_session_deferral


def publish_snapshot() -> None:
    try:
        snapshot.publish_current(timezone.now())
    except OSError as exc:
        msg = f"saved, but the snapshot could not be published: {exc}"
        raise CommandError(msg) from exc


def parsed_args(pairs: list[str]) -> Args:
    args: dict[str, str] = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        if not (separator and name.strip()):
            msg = f"refused: a check's argument is name=value, and {pair!r} is not"
            raise CommandError(msg)
        args[name.strip()] = value.strip()
    return args


def parsed_check(text: str) -> tuple[str, Args]:
    try:
        name, *pairs = split_words(text) or [""]
    except ValueError as exc:
        msg = f"refused: --check is a name then name=value arguments, and {text!r} is not"
        raise CommandError(msg) from exc
    return name, parsed_args(pairs)


def parsed_worker(text: str) -> tuple[str, int | None]:
    role, _, ticket = text.strip().partition("@")
    if ticket and not ticket.isdecimal():
        msg = f"refused: --worker is <role>@<ticket pk>, and {text!r} is not"
        raise CommandError(msg)
    return role, int(ticket) if ticket else None


class ObligationCommands(TyperCommand):
    @command(name="raise")
    def raise_deferral(
        self,
        what: str,
        *,
        why: Annotated[str, typer.Option(help="Why it is deferred, in your own words, at most 280 characters.")] = "",
        due: Annotated[str, typer.Option(help="The day it is due and first checked, YYYY-MM-DD.")] = "",
        check: Annotated[
            str,
            typer.Option(
                help=f"The deciding check, then its arguments, 'NAME k=v k2=v2': {', '.join(sorted(CONDITIONS))}."
            ),
        ] = "",
        worker: Annotated[
            str,
            typer.Option(
                help="Who works it and where: '<role>@<ticket pk>', either side optional; default coordinator."
            ),
        ] = "",
    ) -> None:
        """Raise a deferral: read on its due day, closed when its check passes, else given a worker."""
        condition, condition_args = parsed_check(check)
        role, ticket = parsed_worker(worker)
        try:
            ask = raise_session_deferral(
                SessionDeferral(
                    what=what,
                    why=why,
                    due=due,
                    condition=condition,
                    condition_args=condition_args,
                    role=role,
                    ticket=ticket,
                )
            )
        except OwnerAskError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"ask:{ask.pk}")
        publish_snapshot()
