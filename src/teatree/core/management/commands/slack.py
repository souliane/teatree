"""``t3 <overlay> slack`` — read-only Slack reads from the shell.

``read`` prints the messages of a channel, a DM or a thread, given its id or a
Slack permalink. It reads with the overlay's user token only: the reader in
:mod:`teatree.core.slack_read` admits nothing but ``conversations.history``,
``conversations.replies``, ``conversations.info`` and ``users.info``, and the
command refuses (exit 1) when no user token is configured instead of trying
the bot, which sees only the conversations it was added to.

Each call logs the target, the limit and the calling OS user, never the
message text and never a token.
"""

import logging
from typing import Annotated, NoReturn

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.machine_output import emit
from teatree.core.models.loop_schedule import owner_zone
from teatree.core.slack_read import (
    ReadWindow,
    SlackReadError,
    parse_target,
    read_messages,
    read_only_getter,
    render_json,
    render_text,
)
from teatree.types import RawAPIDict
from teatree.utils.os_login import os_login
from teatree.utils.overlay_pin import pinned_overlay_name

logger = logging.getLogger(__name__)

_MAX_LIMIT = 100


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """``t3 <overlay> slack`` group root."""

    def _refuse(self, reason: str) -> NoReturn:
        self.stderr.write(f"slack read refused: {reason}")
        raise SystemExit(1)

    @command()
    def read(
        self,
        target: Annotated[
            str,
            typer.Argument(
                help="Channel/DM id (C…, D…, G…) or a message permalink; a reply's permalink reads its thread."
            ),
        ],
        *,
        limit: Annotated[
            int, typer.Option("--limit", help="Messages to show (1-100); around a permalink, before and after it.")
        ] = 25,
        before: Annotated[str, typer.Option("--before", help="Only messages before this Slack ts.")] = "",
        after: Annotated[str, typer.Option("--after", help="Only messages after this Slack ts.")] = "",
        as_json: Annotated[bool, typer.Option("--json", help="Print JSON rows instead of text.")] = False,
    ) -> None:
        """Print a channel, DM or thread read with the user token (read-only; exit 1 when refused)."""
        if not 1 <= limit <= _MAX_LIMIT:
            self._refuse(f"--limit must be between 1 and {_MAX_LIMIT}, got {limit}")
        try:
            parsed = parse_target(target)
        except ValueError as exc:
            self._refuse(str(exc))
        logger.info(
            "slack read target=%s ts=%s limit=%d caller=%s overlay=%s",
            parsed.channel,
            parsed.ts or "",
            limit,
            os_login(),
            pinned_overlay_name(),
        )
        backend = messaging_from_overlay(None)
        if backend is None or getattr(type(backend), "is_noop", False):
            self._refuse("this overlay has no Slack messaging backend configured")
        user_token = str(getattr(backend, "user_token", "") or "")
        get = getattr(backend, "get", None)
        if not user_token or not callable(get):
            self._refuse(
                "no Slack user token is configured for this overlay; the bot token is not used for reads "
                "because it sees only the conversations it was added to"
            )

        def user_get(method: str, params: dict[str, str | int]) -> RawAPIDict:
            return get(method, params, token=user_token)

        window = ReadWindow(limit=limit, before=before, after=after)
        notes: list[str] = []
        try:
            rows = read_messages(read_only_getter(user_get), parsed, window, notes)
        except SlackReadError as exc:
            self.stderr.write(str(exc))
            raise SystemExit(1) from exc
        for note in notes:
            self.stderr.write(f"note: {note}")
        if as_json:
            emit(render_json(rows, owner_zone()), json_output=True, out=self.stdout, err=self.stderr)
        elif rows:
            self.stdout.write(render_text(rows, owner_zone()))
        else:
            self.stderr.write(f"no messages in {parsed.channel} for this window")
