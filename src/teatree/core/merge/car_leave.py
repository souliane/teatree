"""The one leave of the factory's own merge train car or queue entry, and the notice for a car that is not its own."""

from collections.abc import Callable
from contextvars import ContextVar

from teatree.core.merge.train_scan import joined_by_the_factory
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.notify import notify_user
from teatree.core.notify_types import NotifyKind
from teatree.utils.pr_ref import PrRef

_leaving: ContextVar[PrRef | None] = ContextVar("leaving_own_car", default=None)


def leave_own_car(ref: PrRef, car: object, leave: Callable[[], None]) -> bool:
    """Take the request off its train or queue only while the live *car* is the one the factory's own join created."""
    if not joined_by_the_factory(ref, car):
        return False
    marker = _leaving.set(ref)
    try:
        leave()
    finally:
        _leaving.reset(marker)
    return True


def tell_of_a_car_left_riding(url: str, head: str) -> None:
    notify_user(
        f"{url} rides its merge train or queue at {head[:8]} with a title or description changed since the "
        f"factory's scan. The factory does not know this car as its own, so it stays there.",
        kind=NotifyKind.INFO,
        idempotency_key=f"train-car-left-riding:{url}@{head}",
        audience=NotifyAudience.ADMIN_ESCALATION,
    )


def car_being_left() -> PrRef | None:
    """The request whose own car :func:`leave_own_car` is taking off right now; the write guard admits that leave."""
    return _leaving.get()
