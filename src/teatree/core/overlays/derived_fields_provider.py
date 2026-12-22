"""Core-side provider of what the active overlay derives (``teatree.config.derived_fields``).

``overlay_loader`` calls :func:`build_and_register` with its own ``get_overlay`` at import time, so this module
depends on neither the loader nor the resolver.
"""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from teatree.config.derived_fields import register_derived_fields_provider, register_reviewer_handles_provider

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)

OverlayGetter = Callable[[str | None], "OverlayBase"]


def build_and_register(get_overlay: OverlayGetter) -> None:
    """Register the readers of the overlay's operator aliases and reviewer handles; an unreadable overlay gives none."""

    def _provider(overlay_name: str) -> dict[str, Any]:
        try:
            return {"user_identity_aliases": list(get_overlay(overlay_name or None).operator_identity_aliases())}
        except Exception:
            logger.warning("overlay %r: could not derive the operator identity aliases", overlay_name, exc_info=True)
            return {}

    def _reviewer_handles(overlay_name: str) -> list[str]:
        try:
            return list(get_overlay(overlay_name or None).independent_reviewer_handles())
        except Exception:
            logger.warning("overlay %r: could not read the independent reviewer handles", overlay_name, exc_info=True)
            return []

    register_derived_fields_provider(_provider)
    register_reviewer_handles_provider(_reviewer_handles)
