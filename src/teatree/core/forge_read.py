"""When the forge last gave a DEFINITE answer about a ticket, so an unknown read is visible.

The board janitor keeps a ticket where it is whenever a forge read fails, and the board shows which
states the forge has not confirmed. Every reader of the forge stamps the tickets it got a definite
verdict for; the dashboard marks a live ticket whose stamp is missing or older than
:data:`FORGE_READ_STALE_AFTER` as not re-read. The merge requests of a ticket carry no stamp of their
own: their freshness is how recently the replay driver finished listing their project
(``ReplayCursor``), because a fresh answer about the issue says nothing about the merge request that
decides the column.
"""

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

#: A definite answer about the ticket's own URL (its issue, or the reviewed merge request).
FORGE_READ_KEY = "forge_read_at"
#: Twice the hourly board janitor cadence: one missed run is normal, two are not.
FORGE_READ_STALE_AFTER = timedelta(hours=2)


def is_definite(verdict: object) -> bool:
    """Whether a forge reading is a verdict rather than the ``unknown`` every failure maps to.

    A verdict object carrying a ``state`` is judged by that state. A bare ``True`` is a verdict;
    a bare ``False`` is not, because the completion read answers ``False`` for a failed fetch too.
    """
    state = getattr(verdict, "state", verdict)
    if isinstance(state, bool):
        return state
    return str(getattr(state, "value", state)).strip().lower() not in {"", "unknown"}


def record_forge_reads(
    ticket_ids: Iterable[int | None], *, key: str = FORGE_READ_KEY, confirmed: "Callable[[Ticket], bool] | None" = None
) -> None:
    """Stamp the tickets the source answered for. Recheck any source predicate on the locked row."""
    from teatree.core.models.ticket import Ticket

    ids = {ticket_id for ticket_id in ticket_ids if ticket_id is not None}
    if not ids:
        return
    stamp = timezone.now().isoformat()
    with transaction.atomic():
        for ticket in Ticket.objects.select_for_update().filter(pk__in=ids).order_by("pk"):
            if confirmed is None or confirmed(ticket):
                ticket.merge_extra(set_keys={key: stamp})


def last_forge_read(extra: object, *, key: str = FORGE_READ_KEY) -> datetime | None:
    """The recorded time of the last definite read from *key*'s source in a ticket's ``extra``."""
    raw = extra.get(key) if isinstance(extra, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def forge_read_is_stale(extra: object, *, key: str = FORGE_READ_KEY, now: datetime | None = None) -> bool:
    """Whether *key*'s source gave no definite answer within :data:`FORGE_READ_STALE_AFTER`."""
    read_at = last_forge_read(extra, key=key)
    return read_at is None or (now or timezone.now()) - read_at > FORGE_READ_STALE_AFTER
