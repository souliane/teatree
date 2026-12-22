"""Reference-ratchet staleness on the teatree core clone — a pure trigger.

Of two PRs off a shared base, one can seed a pin in the
``known_unresolved_refs.yaml`` ratchet while the other rewrites the citation it
names. Neither ``refs/pull/N/merge`` contains the other, so both are green
alone and ``main`` goes red when the second lands, with every open PR
inheriting it.

Diagnosis is one command (``t3 tool ratchet-prune``). This scanner reads the maintained core clone's tree and flags the
condition on the next tick instead of waiting for someone to read a CI log.

Detection is from the TREE, not from CI: the stale set is a pure function of the
clone's own baseline versus its own source, so the answer arrives without a forge
round-trip and without waiting for a pipeline. The scan is READ-ONLY — it never
writes to the clone, because a dirty working tree would make
:class:`~teatree.loop.scanners.pull_main_clone.PullMainCloneScanner` skip its
fast-forward, trading one stale artifact for another.

Observe-only. Opening the repair PR by itself would be the
sibling half and is deliberately not built here.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from teatree.loop.scanners.base import ScanSignal
from teatree.quality.ref_baseline import BaselineError, stale_entries

logger = logging.getLogger(__name__)

#: The single signal kind this scanner emits — routed to the
#: ``report_ratchet_staleness`` mechanical handler via ``MECHANICAL_BY_KIND``.
RATCHET_STALENESS_KIND = "ratchet.stale_pins"

_BASELINE_RELPATH = Path("src") / "teatree" / "quality" / "known_unresolved_refs.yaml"


@dataclass(slots=True)
class RatchetStalenessScanner:
    """Emit one signal while the core clone carries stale ratchet pins; nothing when clean."""

    repo: Path
    name: str = "ratchet_staleness"

    def scan(self) -> list[ScanSignal]:
        baseline = self.repo / _BASELINE_RELPATH
        if not baseline.is_file():
            # An old clone has no baseline to be stale against.
            return []
        try:
            stale = stale_entries(self.repo, path=baseline)
        except BaselineError:
            # The read failed loud into the log; the tick must still finish, so this
            # caller absorbs it rather than aborting every other scanner behind it.
            logger.exception("%s: could not read %s", self.name, baseline)
            return []
        rows = sorted((ratchet, path, ref) for ratchet, pins in stale.items() for path, ref in pins)
        if not rows:
            return []
        logger.warning("%s: %d stale ratchet pin(s) on %s", self.name, len(rows), self.repo)
        return [
            ScanSignal(
                kind=RATCHET_STALENESS_KIND,
                summary=f"{len(rows)} stale reference-ratchet pin(s) on the core clone",
                payload={"repo": str(self.repo), "stale": [list(row) for row in rows]},
            )
        ]


__all__ = ["RATCHET_STALENESS_KIND", "RatchetStalenessScanner"]
