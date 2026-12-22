"""The reader of this install's ``overlays`` row for the default overlay; it never raises."""

import logging
from collections.abc import Mapping

from django.db import DatabaseError

from teatree.config.registries import REGISTRY_OVERLAYS
from teatree.core.models import ConfigSetting
from teatree.seam_default.credentials import FACTORY_OVERLAY

logger = logging.getLogger(__name__)


def factory_registry_entry(key: str) -> Mapping[str, object]:
    """The default overlay's entry of the ``overlays`` row, or ``{}`` if the row is missing, malformed or unreadable."""
    try:
        registry = ConfigSetting.objects.get_effective(REGISTRY_OVERLAYS)
    except DatabaseError:
        logger.exception("%s unreadable; ignoring it", key)
        return {}
    entry = registry.get(FACTORY_OVERLAY) if isinstance(registry, dict) else None
    return entry if isinstance(entry, dict) else {}


def factory_registry_int(key: str, *, minimum: int | None = None) -> int | None:
    """The integer under ``key`` in this install's ``overlays`` row, or ``None`` if unset or unusable; never raises."""
    value = factory_registry_entry(key).get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or (minimum is not None and value < minimum):
        logger.error("%s=%r is not a usable integer; ignoring it", key, value)
        return None
    return value


def how_to_set_in_factory_entry(key: str, value: str) -> str:
    """The one instruction that puts ``key`` on the default overlay config; a row written for it alone never does."""
    return (
        f"read the value with t3 teatree config_setting get {REGISTRY_OVERLAYS}, then run "
        f"t3 teatree config_setting set {REGISTRY_OVERLAYS} <quoted JSON> with the {FACTORY_OVERLAY} entry carrying "
        f'"{key}": {value} and every other entry kept'
    )
