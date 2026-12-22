"""The default overlay honours the base hook signatures (the check ty cannot make: its override rule is off)."""

from teatree.seam_default.overlay import DefaultOverlay
from tests._overlay_hooks import overlay_signature_violations


def test_the_factory_overlay_honours_the_base_hook_signatures() -> None:
    assert overlay_signature_violations(DefaultOverlay) == []
