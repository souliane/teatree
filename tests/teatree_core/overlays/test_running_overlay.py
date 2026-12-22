import os
from unittest.mock import patch

from teatree.core.overlays.repo_ownership import core_owner_overlay, running_overlay_name
from tests.teatree_core.gates._retired_core_registry import (
    CORE_OVERLAY,
    OWNED_CHECKOUT_SLUG,
    OWNER_OVERLAY,
    SUCCESSOR_OVERLAY,
    core_checkout_with_remote,
    owner_registered_core_retired,
    successor_registered_core_retired,
)

_OWNED_REMOTE = f"https://github.com/{OWNED_CHECKOUT_SLUG}.git"
_UNOWNED_REMOTE = "https://github.com/acme/unowned.git"


def test_core_owns_itself_while_it_is_registered() -> None:
    with core_checkout_with_remote(_UNOWNED_REMOTE):
        assert core_owner_overlay() == CORE_OVERLAY


def test_nobody_owns_core_when_it_is_retired_and_no_overlay_declares_the_checkout() -> None:
    with successor_registered_core_retired(), core_checkout_with_remote(_UNOWNED_REMOTE):
        assert core_owner_overlay() is None


def test_the_overlay_declaring_the_checkout_remote_owns_core_once_it_is_retired() -> None:
    with owner_registered_core_retired(), core_checkout_with_remote(_OWNED_REMOTE):
        assert core_owner_overlay() == OWNER_OVERLAY


def test_the_sole_overlay_owns_a_checkout_that_has_no_remote() -> None:
    with successor_registered_core_retired(), core_checkout_with_remote():
        assert core_owner_overlay() == SUCCESSOR_OVERLAY


def test_the_running_overlay_is_the_pinned_one_when_registered() -> None:
    with (
        owner_registered_core_retired(),
        patch.dict(os.environ, {"T3_OVERLAY_NAME": OWNER_OVERLAY}),
    ):
        assert running_overlay_name() == OWNER_OVERLAY


def test_a_pin_on_the_retired_core_does_not_name_the_running_overlay() -> None:
    with successor_registered_core_retired(), patch.dict(os.environ, {"T3_OVERLAY_NAME": CORE_OVERLAY}):
        assert running_overlay_name() == SUCCESSOR_OVERLAY


def test_the_only_registered_overlay_is_the_running_one() -> None:
    with successor_registered_core_retired():
        assert running_overlay_name() == SUCCESSOR_OVERLAY
