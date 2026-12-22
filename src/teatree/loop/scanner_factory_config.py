"""Config-read helpers the scanner factories consume.

The pure DB config / env readers that the ``_*_scanner_for`` builders
in :mod:`teatree.loop.scanner_factories` need — resolving per-overlay Slack id,
identity aliases. Kept apart from the
scanner-construction concern so ``scanner_factories`` stays under the
module-health LOC cap; re-exported there so existing import sites are unchanged.
"""

import logging

from teatree.config import get_effective_settings

logger = logging.getLogger(__name__)


def _user_slack_id_for_overlay(overlay_name: str) -> str:
    """Resolve ``slack_user_id`` for the active overlay (its registry row, else empty).

    Used by PR-sweep for DMs and review-nag for requester identity. Reads the DB
    overlays registry directly so a fresh tick picks up a runtime config change without an overlay reload.
    """
    from teatree.config import load_config

    overlays = load_config().raw.get("overlays") or {}
    if overlay_name and isinstance(overlays.get(overlay_name), dict):
        user_id = overlays[overlay_name].get("slack_user_id", "")
        if user_id:
            return str(user_id)
    return ""


def _user_identity_aliases_for_overlay(overlay_name: str) -> tuple[str, ...]:
    """Resolve ``user_identity_aliases`` honouring any per-overlay override.

    DB-home: resolved via the effective-settings tier for the named
    overlay — an overlay-scoped ``ConfigSetting`` row wins over the global one;
    with no readable value we return the empty tuple so nothing counts as the
    owner and a broken config read does not crash the tick.
    """
    try:
        return tuple(get_effective_settings(overlay_name or None).user_identity_aliases)
    except Exception:  # noqa: BLE001 — never break a tick on a config read.
        logger.warning("Failed to resolve user_identity_aliases for %r; defaulting to empty", overlay_name)
        return ()
