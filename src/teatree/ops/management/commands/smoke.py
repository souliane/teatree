"""``t3 teatree smoke``: file the factory smoke ticket, run the short tier, or say where the open smoke run is."""

from typing import Annotated

import typer
from django.core.management.base import CommandError
from django.utils import timezone
from django_typer.management import TyperCommand, command, initialize

from teatree.core.issue_writes.issue_origin import asked_by_the_caller
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke.smoke_short_tier import run_and_file, short_run
from teatree.smoke.smoke_status import factory_host, open_run_url, start_refusal
from teatree.smoke.smoke_ticket import run_id, smoke_ticket
from teatree.smoke.smoke_trigger import running_version, start_smoke_run
from teatree.ticket_intake.factory_instance import box_name, valid_box_name


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """The factory smoke test: one real ticket that exercises every connector and phase."""

    @command()
    def start(
        self,
        *,
        target: Annotated[str, typer.Option("--target", help="The box the run proves; this box when omitted.")] = "",
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the ticket and write nothing.")] = False,
    ) -> None:
        """File the smoke issue and start it at once: no start card and no intake slot."""
        target = _box(target)
        run = run_id(target, timezone.localdate())
        if dry_run:
            ticket = smoke_ticket(run, target)
            self.stdout.write(f"{ticket.title}\nlabels: {', '.join(ticket.labels)}\n\n{ticket.description}\n")
            return
        host = factory_host()
        if refusal := start_refusal(host):
            raise CommandError(refusal)
        with asked_by_the_caller():
            url = start_smoke_run(host, run, target)
        self.stdout.write(f"filed and started {url}\n")

    @command()
    def short(
        self,
        *,
        target: Annotated[str, typer.Option("--target", help="The box the run proves; this box when omitted.")] = "",
    ) -> None:
        """Run the short tier: scripted steps with no human and no merge, one fix ticket per step that failed."""
        target = _box(target)
        host = factory_host()
        with asked_by_the_caller():
            results, filed = run_and_file(host, short_run(target), target, running_version())
        for result in results:
            self.stdout.write(f"{result.id}: {result.entry.result}, {result.entry.evidence}\n")
        if failed := [result for result in results if result.failing]:
            msg = f"{len(failed)} of {len(results)} steps failed; fix tickets filed now: {len(filed)}"
            raise CommandError(msg)

    @command()
    def status(self) -> None:
        """Name the open smoke run; writes nothing."""
        url = open_run_url(factory_host())
        self.stdout.write(f"the open smoke run: {url}\n" if url else "no smoke run is open\n")


def _box(target: str) -> str:
    target = target or box_name(get_overlay(FACTORY_OVERLAY).config)
    if not valid_box_name(target):
        msg = f"{target!r} is not a box name (1-40 of a-z, 0-9, -)"
        raise CommandError(msg)
    return target
