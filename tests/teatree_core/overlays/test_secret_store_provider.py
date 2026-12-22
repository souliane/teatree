"""The overlay secret store is the first one an overlay carries, and is not ready while overlays are being discovered."""

from types import FunctionType, SimpleNamespace
from unittest.mock import patch

from teatree.core.overlays.secret_store_provider import build_and_register
from teatree.utils import secrets
from tests._overlay_hooks import hooked


def _overlay(store: object | None) -> SimpleNamespace:
    return hooked(SimpleNamespace(), SimpleNamespace() if store is None else SimpleNamespace(secret_store=store))


def _registered_offer(overlays: dict[str, SimpleNamespace], *, discovery: FunctionType) -> secrets.OverlayStoreOffer:
    with patch.object(secrets._store_slot, "overlay_offer", None):
        build_and_register(lambda: overlays, discovery=discovery.__code__)
        offer = secrets._store_slot.overlay_offer
    assert offer is not None
    return offer


def _no_discovery() -> None:
    raise NotImplementedError


def test_the_first_overlay_with_a_store_is_the_one_offered() -> None:
    first, second = object(), object()
    overlays = {"plain": _overlay(None), "first": _overlay(first), "second": _overlay(second)}

    assert _registered_offer(overlays, discovery=_no_discovery)() is first


def test_no_overlay_with_a_store_offers_none() -> None:
    assert _registered_offer({"plain": _overlay(None)}, discovery=_no_discovery)() is None


def test_a_read_made_while_overlays_are_being_discovered_is_not_ready() -> None:
    store = object()
    offers: list[secrets.OverlayStoreOffer] = []

    def discover_overlays() -> object | None:
        return offers[0]()

    offers.append(_registered_offer({"first": _overlay(store)}, discovery=discover_overlays))

    assert discover_overlays() is secrets.NOT_READY
    assert offers[0]() is store
