"""Overlay-name resolution helpers for :mod:`teatree.core.overlay_loader`.

Carved out of ``overlay_loader.py`` to hold that hub under the 500-LOC
module-health cap: the inverse name lookup that stamps ``Ticket.overlay`` at the creation seam.
"""

import logging
from typing import TYPE_CHECKING

from teatree.config import OverlayEntry

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)


def overlay_name_of(overlay: "OverlayBase | None") -> str:
    """The registered name for *overlay*, or ``""`` when it resolves to none.

    The inverse of :func:`~teatree.core.overlay_loader.get_overlay`. Callers that
    already hold the overlay an operation runs under — the ``workspace ticket`` command,
    the CWD-based worktree auto-register — use this to STAMP ``Ticket.overlay`` at the
    creation seam, so attribution never depends on
    :func:`~teatree.core.overlay_loader.infer_overlay_for_url` succeeding. Inference is
    blind to a synthetic ``auto:<branch>`` URL and to an issue filed in a tracker repo no
    overlay declares, and a blank ``overlay`` makes
    :func:`~teatree.core.overlay_loader.get_overlay_for_ticket` fall through to the
    ambiguous ``get_overlay(None)``.
    """
    from teatree.core.overlay_loader import get_all_overlays

    for name, candidate in get_all_overlays().items():
        if candidate is overlay:
            return name
    return ""


def resolve_overlay_name(name: str) -> str | None:
    """Return the canonical registered overlay name for *name*, or ``None``.

    The single source of truth for "is this overlay name dispatchable, and
    under what canonical name". A name that is already a registered overlay
    returns unchanged. A name that matches nothing — a
    removed overlay, a synthetic scanner tag, a typo — returns ``None`` so
    callers can fail it permanently instead of crashing on every retry
    (poison-pill).

    Callers asking only "is this dispatchable?" test ``resolve_overlay_name(x)
    is not None``; an empty/blank ``name`` is the ambient single-overlay default
    and is the caller's responsibility to special-case (it returns ``None``).
    """
    if not name:
        return None
    known = set(_registered_names())
    return name if name in known else None


def _registered_names() -> list[str]:
    from teatree.core.overlay_loader import OverlayConfigResolver

    return OverlayConfigResolver.all_names()


def registered_overlay_name(spelling: str) -> str | None:
    if not spelling:
        return None
    names = _registered_names()
    if spelling in names:
        return spelling
    canonical = OverlayEntry.canonical_overlay_name(spelling)
    for name in names:
        if OverlayEntry.canonical_overlay_name(name) == canonical:
            return name
    return None
