"""The box driver: each followup pass ticks the ledger and publishes its snapshot."""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar

from django.utils import timezone

from teatree.loop.scanners.base import ScanSignal
from teatree.owner_asks import snapshot
from teatree.owner_asks.dispatch import tick


@dataclass(slots=True)
class OwnerAskLoopScanner:
    clock: Callable[[], dt.datetime] = timezone.now
    colleague_action: ClassVar[str | None] = None
    name: str = field(default="factory_owner_ask_loop", init=False)

    def scan(self) -> list[ScanSignal]:
        now = self.clock()
        report = tick(now)
        if report.enabled or report.acted:
            snapshot.publish_current(now)
        if not report.acted:
            return []
        return [
            ScanSignal(
                kind="factory_followup.owner_ask_tick",
                summary=f"owner-ask loop: {report.line}",
                payload={**report.ids(), "unreadable": report.unreadable},
            )
        ]
