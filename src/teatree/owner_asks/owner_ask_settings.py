from collections.abc import Mapping

from teatree.seam_default.registry import factory_registry_entry, factory_registry_int

STALE_AFTER_HOURS = "owner_asks_stale_after_hours"
DEFAULT_STALE_AFTER_HOURS = 24
LOOP_ENABLED = "owner_asks_loop_enabled"
TICK_CAP = "owner_asks_tick_cap"
DEFAULT_TICK_CAP = 5
STALL_AFTER_MINUTES = "owner_ask_stall_after_minutes"
STALL_CARD_AFTER_MINUTES = "owner_ask_stall_card_after_minutes"
COORDINATOR_WATCH_ENABLED = "coordinator_watch_enabled"
DEFAULT_STALL_MINUTES = 30
SWITCHED_ON_AT_DEPLOY = (LOOP_ENABLED, COORDINATOR_WATCH_ENABLED)


def deploy_switches(entry: Mapping[str, object]) -> dict[str, bool]:
    """The keys a deploy writes on: each switch that does not already read on, whatever is stored."""
    return {key: True for key in SWITCHED_ON_AT_DEPLOY if entry.get(key) is not True}


def stale_after_hours() -> int:
    return factory_registry_int(STALE_AFTER_HOURS, minimum=1) or DEFAULT_STALE_AFTER_HOURS


def tick_cap() -> int:
    return factory_registry_int(TICK_CAP, minimum=1) or DEFAULT_TICK_CAP


def stall_after_minutes() -> int:
    return factory_registry_int(STALL_AFTER_MINUTES, minimum=1) or DEFAULT_STALL_MINUTES


def stall_card_after_minutes() -> int:
    return factory_registry_int(STALL_CARD_AFTER_MINUTES, minimum=1) or DEFAULT_STALL_MINUTES


def loop_enabled() -> bool:
    return factory_registry_entry(LOOP_ENABLED).get(LOOP_ENABLED) is not False


def coordinator_watch_enabled() -> bool:
    return factory_registry_entry(COORDINATOR_WATCH_ENABLED).get(COORDINATOR_WATCH_ENABLED) is not False
