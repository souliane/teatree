"""``t3 teatree forge_writer`` — does the boundary around the product writes hold, and which owner pool is held?"""

import httpx
from django_typer.management import TyperCommand, command, initialize

from teatree.box_probe.box_probe_rows import State
from teatree.forge_writer import owner_pool_source
from teatree.forge_writer.owner_verb_record import LOG_ROWS_ASKED, OwnerVerbReport
from teatree.forge_writer.probe.boundary import forge_writer_rows, measurement_rows
from teatree.forge_writer.relay import ForgeWriterRelay, ForgeWriterUnavailableError
from teatree.forge_writer.transport import NoWriteTokenError


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Ask whether the forge writer's boundary holds: probe, and read the owner pool the writer holds."""

    @command()
    def probe(self) -> None:
        """Run inside the box's worker: the writer, the metadata server, Secret Manager and the bot.

        It sends GET requests only. Exit 0 when no row is red.
        """
        rows = forge_writer_rows()
        for row in rows:
            self.stdout.write(row.render())
        if any(row.state is State.RED for row in rows):
            raise SystemExit(1)

    @command()
    def measure(self) -> None:
        """The acceptance measurement of the writer rules, read only: exit 0 only when all six rows are ok."""
        rows = measurement_rows()
        for row in rows:
            self.stdout.write(row.render())
        if any(row.state is not State.OK for row in rows):
            raise SystemExit(1)

    @command(name="owner-verbs")
    def owner_verbs(self) -> None:
        """Run inside the worker: PASS or GAP for each approve and merge row in the writer's own log, read only.

        Exit 0 only when at least one row exists and every row names who, what and the head.
        """
        relay = ForgeWriterRelay.for_venue()
        if relay is None:
            self.stderr.write("GAP no forge writer on this venue, so its log cannot be read")
            raise SystemExit(1)
        try:
            entries = relay.log_latest(LOG_ROWS_ASKED)
        except (ForgeWriterUnavailableError, httpx.HTTPError) as exc:
            self.stderr.write(f"GAP the writer's log cannot be read ({type(exc).__name__})")
            raise SystemExit(1) from None
        report = OwnerVerbReport.of(entries)
        for line in report.lines():
            self.stdout.write(line)
        if not report.passed:
            raise SystemExit(1)

    @command(name="owner-pool-status")
    def owner_pool_status(self) -> None:
        """Run inside the writer: load the owner pool as the writer does and print its source, class and account."""
        pool = owner_pool_source.owner_pool_store(owner_pool_source.OwnerPoolSource.for_venue())
        try:
            account = pool.grant().handle
        except NoWriteTokenError:
            account = ""
        self.stdout.write(f"source={pool.source} class={pool.error_class} account={account or '-'}")
        if not account:
            raise SystemExit(1)
