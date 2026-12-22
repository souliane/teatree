"""``loops_tick`` full-fleet scan scoping, off the preset model and onto the box.

The active overlay's ``scanned_overlays`` restricts the full-fleet scan to the named backends; every
fallback (no declaration, no matching overlay, no overlay) scans the whole fleet, because a
typo must not silently stop the factory.

The last test is the one that made the relocation worth doing: the scope must be the
same whichever preset is active. It fails against the preset-carried version, where a
preset with no scope of its own widened the sweep to the whole fleet the moment the
operator went AFK.
"""

from unittest.mock import patch

import django.test
from django.core.exceptions import ImproperlyConfigured

from teatree.core.backend_factory import OverlayBackends
from teatree.core.management.commands.loops_tick import _focus_scoped_backends
from teatree.core.models import Mode, ModeOverride
from teatree.core.overlay import OverlayBase

_FLEET = [OverlayBackends(name="primary"), OverlayBackends(name="dayjob")]
_PATCH_FLEET = "teatree.core.management.commands.loops_tick.iter_overlay_backends"
_PATCH_OVERLAY = "teatree.core.management.commands.loops_tick.get_overlay"


class _ScanningOverlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return []

    def get_provision_steps(self, worktree: object) -> list:
        return []


def _overlay_scanning(*names: str) -> _ScanningOverlay:
    overlay = _ScanningOverlay()
    overlay.config.scanned_overlays = list(names)
    return overlay


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestFocusScopedBackends(django.test.TestCase):
    def _scoped(self, overlay: OverlayBase) -> list[OverlayBackends]:
        with patch(_PATCH_FLEET, return_value=_FLEET), patch(_PATCH_OVERLAY, return_value=overlay):
            return _focus_scoped_backends()

    def test_no_declared_scope_scans_the_whole_fleet(self) -> None:
        assert self._scoped(_overlay_scanning()) == _FLEET

    def test_scope_restricts_to_the_named_backend(self) -> None:
        assert [backend.name for backend in self._scoped(_overlay_scanning("primary"))] == ["primary"]

    def test_non_matching_scope_falls_back_to_whole_fleet(self) -> None:
        assert self._scoped(_overlay_scanning("ghost-overlay")) == _FLEET

    def test_an_unreadable_overlay_scans_the_whole_fleet_rather_than_nothing(self) -> None:
        with patch(_PATCH_FLEET, return_value=_FLEET), patch(_PATCH_OVERLAY, side_effect=ImproperlyConfigured("none")):
            assert _focus_scoped_backends() == _FLEET

    def test_the_scope_does_not_change_when_the_active_preset_does(self) -> None:
        Mode.objects.create(name="afk", entries={})
        ModeOverride.objects.set_override("afk", reason="test override")
        assert [backend.name for backend in self._scoped(_overlay_scanning("primary"))] == ["primary"]
