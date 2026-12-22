"""The one home of the overlay a run, or a block of work, is pinned to."""

from contextlib import AbstractContextManager, nullcontext

from teatree.utils.env import getenv, scoped_environ

OVERLAY_NAME_ENV = "T3_OVERLAY_NAME"


def pinned_overlay_name() -> str:
    """The pinned overlay's name, empty when nothing pins one."""
    return getenv(OVERLAY_NAME_ENV)


def overlay_pinned(name: str) -> AbstractContextManager[None]:
    """Pin *name* for the block, in this context alone; an empty *name* leaves the pin as it is."""
    return scoped_environ({OVERLAY_NAME_ENV: name}) if name else nullcontext()
