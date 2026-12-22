"""Scanner that runs the two-hourly owner-DM hygiene pass, a duty of the ``housekeeping`` loop.

Thin: the decision logic is :mod:`teatree.core.owner_dm_sweep`. Housekeeping ticks hourly, so
the pass runs on even UTC hours and looks back over the two hours since the previous one; a
thread a skipped pass missed is still inside the sweep's own cutoff window.

It emits a :class:`ScanSignal` ONLY when it actually resolved something. A pass with
nothing to do is silent by design: the duty exists to reduce what the owner reads, so a
"swept, nothing to do" line would be the exact noise it removes.
"""

import datetime as dt
import logging
from dataclasses import dataclass

from django.db import OperationalError, ProgrammingError
from django.utils import timezone

from teatree.loop.scanners.base import ScanSignal

logger = logging.getLogger(__name__)

DM_SWEEP_PERIOD = dt.timedelta(hours=2)


def dm_sweep_due(now: dt.datetime) -> bool:
    return now.astimezone(dt.UTC).hour % 2 == 0


@dataclass(slots=True)
class DmSweepScanner:
    name: str = "dm_sweep"

    def scan(self) -> list[ScanSignal]:
        from teatree.core.owner_dm_sweep import SweepSeams, run_sweep

        now = timezone.now()
        if not dm_sweep_due(now):
            return []
        try:
            result = run_sweep(since=now - DM_SWEEP_PERIOD, seams=SweepSeams())
        except (OperationalError, ProgrammingError):
            logger.info("%s: tables unavailable (DB not migrated yet) — skipping", self.name)
            return []
        if result.silent:
            return []
        return [
            ScanSignal(
                kind="dm_sweep.resolved",
                summary=f"resolved {result.resolved} owner DM thread(s) that no longer need you",
                payload={"resolved": result.resolved, "left_open": result.left_open},
            ),
        ]


__all__ = ["DM_SWEEP_PERIOD", "DmSweepScanner", "dm_sweep_due"]
