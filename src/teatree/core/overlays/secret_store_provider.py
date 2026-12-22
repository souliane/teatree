"""Core-side provider for the overlay secret store seam in ``teatree.utils.secrets``."""

import inspect
from collections.abc import Callable, Mapping
from types import CodeType, FrameType
from typing import TYPE_CHECKING

from teatree.utils.secrets import NOT_READY, NotReady, OverlayResolver, register_overlay_store_offer

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


def build_and_register(all_overlays: Callable[[], Mapping[str, "OverlayBase"]], *, discovery: CodeType) -> None:
    """Offer the first secret store an overlay carries; not ready while *discovery* runs, which would recurse."""

    def offer() -> OverlayResolver | NotReady | None:
        frame: FrameType | None = inspect.currentframe()
        while frame is not None and frame.f_code is not discovery:
            frame = frame.f_back
        if frame is not None:
            return NOT_READY
        offered = (overlay.secret_store for overlay in all_overlays().values())
        return next((hook for hook in offered if hook is not None), None)

    register_overlay_store_offer(offer)
