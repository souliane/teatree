"""``t3 teatree outlook`` — read one person's own mail and calendar headlessly, never writing.

The exit code names what went wrong, because each has a different fix:

* ``0`` — the read succeeded
* ``1`` — Microsoft answered with a failure none of the below covers
* ``2`` — the mailbox holds no such item
* ``3`` — the registration is not in the secret store, or the person has not connected Microsoft
* ``5`` — Microsoft refused the stored registration
* ``6`` — Microsoft was never reached
* ``7`` — the person's connection holds no permission to read this mailbox
* ``8`` — the request is not one the mailbox can answer (a date that is no ISO date, a query Outlook refuses)
"""

import json as json_lib
from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.outlook import outlook
from teatree.user_secrets import personal_mailbox

_JSON = typer.Option("--json", help="Emit machine-readable JSON.")
_AS = typer.Option(
    "--as", help="The admin whose own mailbox is read; with none named it is the admin who holds the merge pool."
)
_DATE_HELP = "ISO date or time; a date alone is its midnight UTC."
_MAIL_LINE = "{received}  {from}  {subject}  {internet_message_id}"
_MAIL_TEXT = "{received}  {from}  {subject}\n\n{body}"
_EVENT_LINE = "{start}  {end}  {subject}"


class Command(TyperCommand):
    @initialize()
    def init(self, handle: Annotated[str, _AS] = "") -> None:
        """Group root — the admin whose own mailbox the sub-command reads: the one named, else the pool's holder."""
        self.handle = handle

    @command(name="messages")
    def messages(
        self,
        *,
        search: Annotated[str, typer.Option("--search", help="Outlook query text, for example a subject word.")] = "",
        since: Annotated[str, typer.Option("--since", help=_DATE_HELP)] = "",
        until: Annotated[str, typer.Option("--until", help=_DATE_HELP)] = "",
        limit: Annotated[int, typer.Option("--limit", help=f"Most mails to list (at most {outlook.MAX_ROWS}).")] = 25,
        json_output: Annotated[bool, _JSON] = False,
    ) -> None:
        """List sent and received mail, newest first; drafts are never listed."""
        with self._reporting():
            found = personal_mailbox.open_for_admin(self.handle).messages(
                search=search, since=since, until=until, limit=limit
            )
        self._emit(found, json_output=json_output, line=_MAIL_LINE)

    @command(name="show")
    def show(
        self,
        message_id: Annotated[str, typer.Argument(help="The id `messages` listed.")],
        *,
        json_output: Annotated[bool, _JSON] = False,
    ) -> None:
        """Print one mail with its body as text."""
        with self._reporting():
            found = personal_mailbox.open_for_admin(self.handle).message(message_id)
        self._emit([found], json_output=json_output, line=_MAIL_TEXT)

    @command(name="events")
    def events(
        self,
        *,
        start: Annotated[str, typer.Option("--start", help=_DATE_HELP)],
        end: Annotated[str, typer.Option("--end", help=_DATE_HELP)],
        subject: Annotated[str, typer.Option("--subject", help="Text the subject holds, in any case.")] = "",
        limit: Annotated[int, typer.Option("--limit", help=f"Most events to list (at most {outlook.MAX_ROWS}).")] = 100,
        json_output: Annotated[bool, _JSON] = False,
    ) -> None:
        """List calendar occurrences in a window, oldest first, times in UTC."""
        with self._reporting():
            found = personal_mailbox.open_for_admin(self.handle).events(
                start=start, end=end, subject=subject, limit=limit
            )
        self._emit(found, json_output=json_output, line=_EVENT_LINE)

    def _emit(self, rows: list[outlook.Row], *, json_output: bool, line: str) -> None:
        if json_output:
            self.stdout.write(json_lib.dumps(rows))
            return
        for row in rows:
            self.stdout.write(line.format(**row))

    @contextmanager
    def _reporting(self) -> Generator[None]:
        try:
            yield
        except outlook.OutlookReadError as failure:
            self.stderr.write(f"FAIL ({failure.reason}): {failure}")
            raise SystemExit(outlook.exit_code_for(failure)) from failure
