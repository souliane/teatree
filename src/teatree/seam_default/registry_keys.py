"""The default overlays-row keys their own readers read live, declared so the row may carry them."""

from typing import Any

from teatree.core.overlay import OverlayConfig


class DefaultRegistryKeys(OverlayConfig):
    """Each is unset here: its reader keeps its own default and refuses a bad value."""

    coordinator_watch_enabled: Any = None
    forge_identity_exceptions: Any = None
    owner_ask_stall_after_minutes: Any = None
    owner_ask_stall_card_after_minutes: Any = None
    owner_asks_loop_enabled: Any = None
    owner_asks_stale_after_hours: Any = None
    owner_asks_tick_cap: Any = None
    self_maintained_repos: Any = None
