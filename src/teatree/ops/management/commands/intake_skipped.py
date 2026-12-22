"""``t3 teatree intake_skipped`` — skipped start proposals, requeueing one, starting any issue, the intake preview."""

import datetime as dt
import json
from typing import Annotated, NoReturn

import typer
from django.core.management.base import CommandError
from django.utils import timezone
from django_typer.management import TyperCommand, command, initialize

from teatree.core.intake.interactive_operator import acting_operator, interactive_operator
from teatree.core.models.errors import StartNotApprovedError
from teatree.core.models.ticket_start_record import StartSource
from teatree.dash import audit
from teatree.ticket_intake.intake_start_gate import (
    SkippedStart,
    StartNotCreatedError,
    StartRefusedError,
    requeue_skipped_start,
    skipped_start_proposals,
    start_issue,
)

_URL_HELP = "The issue URL, as the skipped list prints it."
_REFUSED = "not a skipped start proposal whose skip marker the owner's answer wrote; nothing changed"
_NO_TERMINAL = (
    "; with no terminal this starts nothing the start card has not approved: answer its start card, say "
    '"start <link>" to the factory in Slack, or press Start now on the dashboard'
)


def _age(since: dt.datetime, now: dt.datetime) -> str:
    hours = max(int((now - since).total_seconds() // 3600), 0)
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if days else f"{hours} h"


def _row(item: SkippedStart, now: dt.datetime) -> dict[str, str | int]:
    return {
        "url": item.url,
        "title": item.title,
        "requester": item.requester,
        "skipped_at": item.skipped_at.isoformat(),
        "age": _age(item.skipped_at, now),
        "question_id": item.question_id,
    }


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Skipped start proposals: list them, start one now or put one back; and preview what intake takes."""

    @command()
    def skipped(
        self,
        *,
        as_json: Annotated[bool, typer.Option("--json", help="Print the list as JSON.")] = False,
    ) -> None:
        """List the skipped start proposals, newest first: url, title, requester, skip time and age."""
        now = timezone.now()
        rows = [_row(item, now) for item in skipped_start_proposals()]
        if as_json:
            self.stdout.write(json.dumps(rows, indent=2))
            return
        if not rows:
            self.stdout.write("no skipped start proposals")
            return
        for row in rows:
            self.stdout.write(
                f"{row['url']}  {row['title']}  requested by {row['requester'] or 'nobody known'}"
                f"  skipped {row['skipped_at']} ({row['age']} ago)"
            )

    @command()
    def preview(self) -> None:
        """Print, as JSON, each issue assigned to the factory and what a tick would decide; it writes nothing."""
        from teatree.loop.issue_intake_build import preview_intake

        rows = [
            {
                "overlay": overlay,
                "url": decision.url,
                "title": decision.title,
                "takes": decision.taken,
                "decision": decision.outcome,
                "reason": decision.reason,
            }
            for overlay, decision in preview_intake()
        ]
        self.stdout.write(json.dumps(rows, indent=2))

    @command()
    def start(self, url: Annotated[str, typer.Argument(help="The issue URL, in a repo intake scans.")]) -> None:
        """Start an issue now when an admin runs this at a terminal; a headless run starts nothing.

        From an agent, the admin's own Slack message giving the issue link starts it.
        """
        operator = ""
        try:
            operator = interactive_operator()
            task = start_issue(url, approved_by=operator, source=StartSource.TERMINAL)
        except (StartRefusedError, StartNotApprovedError) as refused:
            self._refuse("start", url, f"{refused}; nothing changed")
        except StartNotCreatedError as failed:
            audit.record(
                actor=acting_operator(), action="intake:start-failed", target=url, before="", after=str(failed)
            )
            msg = f"{url}: no ticket was started ({failed}){'' if operator else _NO_TERMINAL}"
            raise CommandError(msg) from failed
        audit.record(
            actor=acting_operator(), action="intake:start", target=url, before="", after=f"planning task #{task.pk}"
        )
        self.stdout.write(f"{url}: started, ticket #{task.ticket_id}, planning task #{task.pk}")

    @command()
    def requeue(self, url: Annotated[str, typer.Argument(help=_URL_HELP)]) -> None:
        """Put a skipped issue back in the queue: the start question is asked again when intake next admits it."""
        if not requeue_skipped_start(url):
            self._refuse("requeue", url)
        audit.record(actor=acting_operator(), action="intake:requeue", target=url, before="skipped", after="queued")
        self.stdout.write(f"{url}: queued again; the start question is asked when intake next admits it")

    @staticmethod
    def _refuse(verb: str, url: str, reason: str = _REFUSED) -> NoReturn:
        audit.record(actor=acting_operator(), action=f"intake:{verb}-refused", target=url, before="", after="unchanged")
        msg = f"{url}: {reason}"
        raise CommandError(msg)
