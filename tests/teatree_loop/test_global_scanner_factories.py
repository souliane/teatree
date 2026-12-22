from django.test import TestCase

from teatree.loop.global_scanner_factories import _dogfood_smoke_scanner, build_default_jobs
from tests.teatree_core.gates._retired_core_registry import (
    CORE_OVERLAY,
    OWNED_CHECKOUT_SLUG,
    OWNER_OVERLAY,
    core_checkout_with_remote,
    owner_registered_core_retired,
)

_OWNED_REMOTE = f"https://github.com/{OWNED_CHECKOUT_SLUG}.git"
_UNOWNED_REMOTE = "https://github.com/acme/unowned.git"


def _anchors() -> dict[str, str]:
    jobs = build_default_jobs()
    return {
        job.scanner.name: anchor
        for job in jobs
        if (anchor := getattr(job.scanner, "overlay_name", None) or getattr(job.scanner, "overlay", None))
    }


class GlobalScannersAnchorOnARegisteredOverlay(TestCase):
    def test_a_live_core_anchors_the_global_scanners(self) -> None:
        with core_checkout_with_remote(_UNOWNED_REMOTE):
            anchors = _anchors()
        assert anchors
        assert set(anchors.values()) == {CORE_OVERLAY}

    def test_a_retired_core_anchors_them_on_the_overlay_that_owns_the_checkout(self) -> None:
        with owner_registered_core_retired(), core_checkout_with_remote(_OWNED_REMOTE):
            anchors = _anchors()
        assert anchors
        assert set(anchors.values()) == {OWNER_OVERLAY}

    def test_the_provision_smoke_follows_the_core_owner(self) -> None:
        with owner_registered_core_retired(), core_checkout_with_remote(_OWNED_REMOTE):
            owned = _dogfood_smoke_scanner()
        with owner_registered_core_retired(), core_checkout_with_remote(_UNOWNED_REMOTE):
            unowned = _dogfood_smoke_scanner()
        assert owned is not None
        assert owned.overlay_name == OWNER_OVERLAY
        assert unowned is None
