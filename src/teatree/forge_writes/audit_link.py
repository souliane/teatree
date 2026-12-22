import time
from contextvars import ContextVar

from teatree.core.models.send_audit import SendAudit

_EXPIRES_AFTER_SECONDS = 60.0
_KEPT = 20

type Pending = tuple[float, int, str]

_pending: ContextVar[tuple[Pending, ...]] = ContextVar("forge_write_pending_audits", default=())


def remember(audit: SendAudit) -> None:
    if audit.channel != SendAudit.Channel.GITLAB:
        return
    now = time.monotonic()
    live = tuple(entry for entry in _pending.get() if now - entry[0] < _EXPIRES_AFTER_SECONDS)
    _pending.set((*live, (now, audit.pk, audit.destination.casefold()))[-_KEPT:])


def claim(destination: str) -> int | None:
    now = time.monotonic()
    entries = [entry for entry in _pending.get() if now - entry[0] < _EXPIRES_AFTER_SECONDS]
    matching = [entry for entry in entries if entry[2] == destination.casefold()]
    if not matching:
        _pending.set(tuple(entries))
        return None
    chosen = matching[-1]
    _pending.set(tuple(entry for entry in entries if entry is not chosen))
    return chosen[1]
