from types import SimpleNamespace
from unittest.mock import patch

from teatree.core import overlay_ownership
from tests._overlay_hooks import stub_overlay


def _overlays(**review: object) -> dict[str, SimpleNamespace]:
    return {"acme": stub_overlay(**review)}


def test_an_overlay_without_the_hooks_owns_every_item_and_adds_no_label() -> None:
    with patch.object(overlay_ownership, "all_overlays", return_value=_overlays()):
        assert overlay_ownership.owns_forge_item({"labels": ["factory::other"]}) is True
        assert overlay_ownership.with_instance_labels(["backend"]) == ["backend"]


def test_the_overlay_decides_ownership_and_its_labels_join_the_callers_once() -> None:
    hooks = _overlays(
        owns_forge_item=lambda payload: "factory::box" in payload["labels"],
        instance_labels=lambda labels: labels if "factory::other" in labels else [*labels, "factory::box"],
    )
    with patch.object(overlay_ownership, "all_overlays", return_value=hooks):
        assert overlay_ownership.owns_forge_item({"labels": ["factory::other"]}) is False
        assert overlay_ownership.owns_forge_item({"labels": ["factory::box"]}) is True
        assert overlay_ownership.with_instance_labels(["backend", "factory::box"]) == ["backend", "factory::box"]
        assert overlay_ownership.with_instance_labels(["nit"]) == ["nit", "factory::box"]
        assert overlay_ownership.with_instance_labels(["factory::other"]) == ["factory::other"]
