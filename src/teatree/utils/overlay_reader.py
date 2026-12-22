"""The one read of every registered overlay for modules that sit below ``teatree.core``.

``teatree.core.overlay_loader`` registers its reader at import; a caller below it asks here instead of importing it.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.overlay_hooks import OptionalHooks

type OverlayReader = Callable[[], Mapping[str, OptionalHooks]]


@dataclass(slots=True)
class _OverlayReaderSlot:
    read: OverlayReader | None = None

    def register(self, read: OverlayReader) -> None:
        self.read = read

    def all_overlays(self) -> Mapping[str, OptionalHooks]:
        if self.read is None:
            ensure_django()
        if self.read is None:
            from django.core.exceptions import ImproperlyConfigured

            msg = "no overlay reader registered; teatree.core.overlay_loader has not been imported"
            raise ImproperlyConfigured(msg)
        return self.read()


_slot = _OverlayReaderSlot()
register_overlay_reader = _slot.register
all_overlays = _slot.all_overlays
