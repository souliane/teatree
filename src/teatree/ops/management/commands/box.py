"""``t3 teatree box`` — the deployed factory box, read without changing it."""

import dataclasses
import datetime as dt
import json
from pathlib import Path
from typing import Annotated

import typer
from django.utils import timezone
from django_typer.management import TyperCommand, command, initialize

from teatree.box_probe import box_names, box_probe, box_probe_rows
from teatree.box_probe.forge_reach_record import ForgeReachRecord, record_directory


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Read the deployed factory box without changing it: probe | forge-reach | names."""

    @command()
    def probe(self) -> None:
        """Run inside the box's worker: the connector, model-credential, skill, setup, loop and CLI rows."""
        rows = box_probe.collect(home=Path.home())
        for row in rows:
            self.stdout.write(row.render())
        if box_probe_rows.failing(rows):
            raise SystemExit(1)

    @command(name="forge-reach")
    def forge_reach(
        self,
        hours: Annotated[int, typer.Option("--hours", min=1, help="How many hours of the record to report.")] = 24,
        directory: Annotated[Path | None, typer.Option("--directory", help="The record directory to read.")] = None,
    ) -> None:
        """Report how connects to the forge and Slack ended, per hour, vantage, destination and address family."""
        now = timezone.now()
        record = ForgeReachRecord.read(now, span=dt.timedelta(hours=hours), directory=directory or record_directory())
        for line in record.report(now):
            self.stdout.write(line)

    @command()
    def names(
        self,
        *,
        json_output: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
    ) -> None:
        """List the loop, setting, task and overlay names box rows store, and whether the running code knows each."""
        kinds = box_names.snapshot()
        if json_output:
            self.stdout.write(json.dumps([dataclasses.asdict(kind) for kind in kinds]))
            return
        for kind in kinds:
            if kind.unreadable:
                self.stdout.write(f"{kind.kind}\tunreadable\t{kind.unreadable}")
            for name in kind.names:
                self.stdout.write(f"{kind.kind}\t{'known' if name.known else 'unknown'}\t{name.name}\t{name.rows}")
