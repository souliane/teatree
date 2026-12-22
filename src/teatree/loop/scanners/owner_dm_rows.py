"""The stored DM rows each overlay's configured owner sent, resolved through that overlay's backend."""

import logging
from collections.abc import Callable

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.models.pending_chat_injection import PendingChatInjectionQuerySet
from teatree.loop.owner_identity import configured_owner_id

logger = logging.getLogger(__name__)


def _owner_of(overlay: str, backend_for: Callable[[str], object]) -> str:
    try:
        return configured_owner_id(backend_for(overlay))
    except Exception:
        logger.exception("Could not read the owner of overlay %r; its rows are not owner work", overlay)
        return ""


def owner_rows(
    rows: PendingChatInjectionQuerySet, backend_for: Callable[[str], object]
) -> PendingChatInjectionQuerySet:
    overlays = rows.order_by().values_list("overlay", flat=True).distinct()
    return rows.sent_by_owners({overlay: _owner_of(overlay, backend_for) for overlay in overlays})


def owner_dm_rows(rows: PendingChatInjectionQuerySet) -> PendingChatInjectionQuerySet:
    return owner_rows(rows, lambda overlay: messaging_from_overlay(overlay or None))
