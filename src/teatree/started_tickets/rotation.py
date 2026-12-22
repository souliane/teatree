"""Where a budgeted walk over the started tickets stopped; a file, since a row per ticket costs a write each walk."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from teatree.core.models import Ticket
from teatree.paths import data_dir_root

logger = logging.getLogger(__name__)

_CURSOR_NAME = "started-ticket-sweep.cursor"


def _cursor_path() -> Path:
    return data_dir_root() / _CURSOR_NAME


@dataclass(frozen=True, slots=True)
class Rotation:
    after: int

    @classmethod
    def load(cls) -> "Rotation":
        try:
            return cls(int(_cursor_path().read_text(encoding="utf-8").strip() or 0))
        except FileNotFoundError:
            return cls(0)
        except (OSError, ValueError):
            logger.warning("The started-ticket sweep cursor %s is unreadable; the walk starts again", _cursor_path())
            return cls(0)

    def order(self, tickets: Sequence[Ticket]) -> list[Ticket]:
        """*tickets* by pk, starting after the ticket the last walk stopped behind."""
        ranked = sorted(tickets, key=lambda ticket: ticket.pk)
        return [ticket for ticket in ranked if ticket.pk > self.after] + [
            ticket for ticket in ranked if ticket.pk <= self.after
        ]


def save(walked: Sequence[int], *, unfinished: set[int], complete: bool) -> None:
    """Resume before the first walked ticket left unfinished, after the last one walked, or from the start."""
    stop = next((index for index, pk in enumerate(walked) if pk in unfinished), None)
    if stop is None and complete:
        _cursor_path().unlink(missing_ok=True)
        return
    if not walked or stop == 0:
        return
    _write(walked[(len(walked) if stop is None else stop) - 1])


def _write(after: int) -> None:
    target = _cursor_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, prefix=".sweep-cursor-", delete=False) as handle:
        handle.write(str(after))
    Path(handle.name).replace(target)
