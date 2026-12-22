"""What every forge's replay shares: its counts, its windows and the per-project run that keeps a failed cursor."""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta

from teatree.core.views._webhook_persistence import IngestOutcome
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass

logger = logging.getLogger(__name__)

FIRST_LOOKBACK = timedelta(hours=1)
#: How far back a project with no cursor reaches for the first request we followed in it.
FIRST_REACH = timedelta(days=7)
#: A listing reaches back past its cursor, so a change that landed while the last one ran is read twice and deduped.
OVERLAP = timedelta(minutes=2)
PAGE = 100


@dataclass(frozen=True, slots=True)
class Replayed:
    new: int = 0
    duplicate: int = 0
    skipped: int = 0

    def __add__(self, other: "Replayed") -> "Replayed":
        return Replayed(self.new + other.new, self.duplicate + other.duplicate, self.skipped + other.skipped)

    @classmethod
    def of(cls, outcome: IngestOutcome) -> "Replayed":
        return cls(duplicate=1) if outcome is IngestOutcome.DUPLICATE else cls(new=1)


def replay_each(scanner: str, slugs: Iterable[str], replay: Callable[[str], object]) -> None:
    """Replay every project; one that fails keeps its cursor, the others move, and the scan names it."""
    failed = []
    for slug in slugs:
        try:
            replay(slug)
        except Exception:
            logger.exception("%s: replay of %s failed, its cursor stays", scanner, slug)
            failed.append(slug)
    if failed:
        raise ScannerError(
            scanner=scanner,
            error_class=ScannerErrorClass.UNKNOWN,
            detail=f"replay failed for {', '.join(failed)}",
        )
