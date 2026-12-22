"""``t3 teatree coordinator`` — whether the resident coordinator is alive, read from rows and live sessions."""

import json
from typing import Annotated

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.agents.coordinator_heartbeat import heartbeat_now
from teatree.seam_default.credentials import FACTORY_OVERLAY


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Read the resident coordinator without changing it: status."""

    @command()
    def status(self, *, as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False) -> None:
        """Generation, seat, last beat and last turn; exits 1 while the resident holds its seat but is stale."""
        heartbeat = heartbeat_now(FACTORY_OVERLAY)
        if as_json:
            self.stdout.write(
                json.dumps(
                    {
                        "generation": heartbeat.generation,
                        "task": heartbeat.seat.pk if heartbeat.seat else None,
                        "queued": heartbeat.queued.pk if heartbeat.queued else None,
                        "fresh": heartbeat.fresh,
                        "stale": heartbeat.stale,
                        "beat_at": heartbeat.beat_at.isoformat() if heartbeat.beat_at else None,
                        "last_turn_at": heartbeat.last_turn_at.isoformat() if heartbeat.last_turn_at else None,
                    }
                )
            )
        else:
            self.stdout.write(heartbeat.line())
        if heartbeat.stale:
            raise SystemExit(1)
