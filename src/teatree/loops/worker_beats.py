"""Steps an overlay asks the worker to run on every supervisor beat; one failing step never stops the others."""

import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)

_BEATS: dict[str, Callable[[], object]] = {}


def register_worker_beat(name: str, step: Callable[[], object]) -> None:
    _BEATS[name] = step


def run_worker_beats() -> None:
    for name, step in tuple(_BEATS.items()):
        try:
            step()
        except Exception:
            logger.warning("The worker beat %s failed; it runs again on the next beat.", name, exc_info=True)
