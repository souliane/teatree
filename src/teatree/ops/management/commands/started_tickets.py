"""``t3 teatree started_tickets`` — what the sweep would do to each started ticket, and a run's publish and fetch."""

import json
from dataclasses import asdict
from typing import Annotated

import typer
from django.core.management.base import CommandError
from django_typer.management import TyperCommand, command, initialize

from teatree.agent_sandbox import ref_prefetch
from teatree.core.models import Task, Ticket
from teatree.mcp.run_scope import ticket_references
from teatree.started_tickets.publish import PublishRefusedError, publish_unpushed
from teatree.started_tickets.sweep import sweep

_JSON_HELP = "Emit one object per ticket as JSON."
_REPLACE_HELP = "Replace the pushed copy of the work branch with the local tip; needs the owner's recorded yes."


def _ticket_named(ref: str) -> Ticket:
    """A run's bound allows any reference to its ticket, and a bare issue number can also be another ticket's pk."""
    task = Task.objects.task_of_this_run()
    if refusal := Task.objects.unresolved_run_task(task):
        raise PublishRefusedError(refusal)
    if task is None:
        return Ticket.objects.resolve(ref)
    ticket = task.ticket
    if ref not in ticket_references(ticket):
        msg = f"{ref!r} is not the ticket of the run that asked (task {task.pk})"
        raise PublishRefusedError(msg)
    return ticket


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """The started-ticket sweep: report, and the e2e run's publish of its own commits."""

    @command()
    def report(self, *, as_json: Annotated[bool, typer.Option("--json", help=_JSON_HELP)] = False) -> None:
        """Classify every started ticket and name the action the next sweep takes; writes nothing."""
        outcomes = sweep(dry_run=True)
        if as_json:
            self.stdout.write(json.dumps([asdict(outcome) for outcome in outcomes], indent=2))
            return
        for outcome in outcomes:
            self.stdout.write(
                f"{outcome.ticket}\t{outcome.state}\t{outcome.kind}\t{outcome.action}\t{outcome.url}\t{outcome.reason}"
            )

    @command()
    def publish(
        self,
        ticket: Annotated[str, typer.Argument(help="The ticket of this run: its pk, issue number or URL.")],
        *,
        replace: Annotated[bool, typer.Option("--force-with-lease", help=_REPLACE_HELP)] = False,
    ) -> None:
        """Push the commits the ticket's checkouts hold on no remote, then read the merge request head back."""
        try:
            published = publish_unpushed(_ticket_named(ticket), replace=replace)
        except Ticket.DoesNotExist as exc:
            msg = f"no ticket {ticket!r}"
            raise CommandError(msg) from exc
        except PublishRefusedError as exc:
            raise CommandError(str(exc)) from exc
        for line in published.lines():
            self.stdout.write(line)

    @command(name="fetch-refs")
    def fetch_refs(
        self,
        ticket: Annotated[str, typer.Argument(help="The ticket of this run: its pk, issue number or URL.")],
        refs: Annotated[list[str], typer.Argument(help="Branch names, or refs/heads/... and refs/tags/... names.")],
    ) -> None:
        """Fetch the named forge refs into the ticket's checkouts through the worker, as origin's tracking refs."""
        try:
            outcome = ref_prefetch.fetch_refs(_ticket_named(ticket), refs)
        except Ticket.DoesNotExist as exc:
            msg = f"no ticket {ticket!r}"
            raise CommandError(msg) from exc
        except PublishRefusedError as exc:
            raise CommandError(str(exc)) from exc
        if outcome.unreadable or outcome.missing:
            msg = outcome.unreadable or f"the forge has no {', '.join(outcome.missing)}"
            raise CommandError(msg)
        self.stdout.write(f"fetched {' '.join(refs)}")
