"""The model context windows tuning value: an unreadable store falls back to the shipped default, loudly and once.

This is a tuning value, not an owner decision or a security switch, so a locked, empty or corrupt config
store must not fail the run that reads it. Every other key keeps its fail-loud reader.
"""

import logging

from teatree.agents.degraded_tuning import clear_degraded, record_degraded
from teatree.config import cold_reader
from teatree.config.registries import COLD_SETTINGS

logger = logging.getLogger(__name__)

KEY = "agent_model_context_windows"
_UNREADABLE = "the config store could not be read (unreachable, locked past the lock timeout, empty or corrupt)"
_warned: set[str] = set()


def _positive_windows(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): value
        for name, value in raw.items()
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
    }


def configured_context_windows(*, db_url: str | None = None) -> dict[str, int]:
    """The stored window per exact model id, or the shipped default when the store cannot be read."""
    read = cold_reader.read_setting_confirmed(KEY, db_url=db_url)
    if not read.readable:
        if KEY not in _warned:
            _warned.add(KEY)
            logger.warning("%s could not be read; running on its shipped default (%s)", KEY, _UNREADABLE)
        record_degraded(KEY, _UNREADABLE)
        return _positive_windows(COLD_SETTINGS[KEY].default)
    clear_degraded(KEY)
    return _positive_windows(read.value)
