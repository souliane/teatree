"""Overlay-encapsulation fitness functions (every overlay is held to them).

These two structural gates live in teatree and run against every overlay
registered on the test host (here only the bundled ``t3_teatree``); they enforce,
from teatree, two encapsulation invariants:

E5 — an overlay that overrides ``visual_qa_targets`` MUST also override
``classify_customer_display_impact`` (a VQA target with no display-impact
classifier is an incoherent half-declaration).

E7 — a class registered on the ``teatree.overlays`` entry point inherits
``OverlayBase`` and, for the hooks it overrides, the per-concern hook classes
(``ProvisioningHooks`` and its siblings): no other base, and no ``*Mixin`` base.

Both PASS on HEAD (the bundled overlay + scaffolder template conform). Each gate
carries a local-subclass anti-vacuity proof so the predicate is observed to BITE
without depending on a misconfigured registered overlay (which would make CI red
on this host). The registry-level assertion is the live gate; the local-subclass
assertion is the anti-vacuity proof.
"""

from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.core.overlays.e2e import E2eHooks
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.overlays.review import ReviewHooks
from teatree.core.overlays.runtime import RuntimeHooks
from tests._overlay_answer import every_overlay_core_can_load

_HOOK_CLASSES = (ProvisioningHooks, RuntimeHooks, E2eHooks, ReviewHooks, ConnectorHooks, MetadataHooks)


def _review_is_overridden(overlay: object, hook_name: str) -> bool:
    base_method = getattr(ReviewHooks, hook_name, None)
    inst_method = getattr(type(overlay), hook_name, None)
    if base_method is None or inst_method is None:
        return False
    return inst_method is not base_method


def _overrides_visual_qa_without_display_impact(overlay: object) -> bool:
    """The E5 violation predicate: VQA override without the display-impact override.

    Both hooks are methods of the overlay class, so the check compares the overlay's
    methods against the ``ReviewHooks`` defaults.
    """
    return _review_is_overridden(overlay, "visual_qa_targets") and not _review_is_overridden(
        overlay,
        "classify_customer_display_impact",
    )


# --- E5: visual_qa_targets ⇒ classify_customer_display_impact -----------------


def test_every_registered_overlay_pairs_visual_qa_with_display_impact() -> None:
    offenders = [
        name for name, overlay in get_all_overlays().items() if _overrides_visual_qa_without_display_impact(overlay)
    ]
    assert not offenders, (
        "overlay overrides review.visual_qa_targets but NOT review.classify_customer_display_impact "
        f"(E5 — a VQA target needs a display-impact classifier): {offenders}"
    )


def test_e5_predicate_bites_on_a_half_declared_overlay() -> None:
    # Anti-vacuity: a throwaway overlay whose review facet overrides only
    # visual_qa_targets MUST be flagged; one that overrides both MUST NOT.
    class _OnlyVisualQAReview(ReviewHooks):
        def visual_qa_targets(self, changed_files: list[str]) -> list[str]:
            _ = changed_files
            return ["/"]

    class _OnlyVisualQA(_OnlyVisualQAReview, OverlayBase):
        def get_repos(self) -> list[str]:
            return []

        def get_provision_steps(self, worktree: object) -> list:
            _ = worktree
            return []

    assert _overrides_visual_qa_without_display_impact(_OnlyVisualQA())

    class _BothReview(ReviewHooks):
        def visual_qa_targets(self, changed_files: list[str]) -> list[str]:
            _ = changed_files
            return ["/"]

        def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
            _ = changed_files
            return True

    class _BothOverridden(_BothReview, _OnlyVisualQA):
        pass

    assert not _overrides_visual_qa_without_display_impact(_BothOverridden())


# --- E7: entry-point overlays inherit ONLY from OverlayBase -------------------


def _has_mixin_base(cls: type) -> bool:
    """The E7 violation predicate: a base other than OverlayBase or a hook class, or a *Mixin*."""
    for base in cls.__bases__:
        if base.__name__.endswith("Mixin"):
            return True
        if base is not OverlayBase and not issubclass(base, _HOOK_CLASSES):
            return True
    return False


def test_every_entry_point_overlay_inherits_only_overlay_base_and_hook_classes() -> None:
    offenders: dict[str, list[str]] = {}
    for ep in every_overlay_core_can_load():
        cls = ep.load()
        if _has_mixin_base(cls):
            offenders[ep.value] = [b.__name__ for b in cls.__bases__]
    assert not offenders, (
        "entry-point overlay class has a base that is neither OverlayBase nor a hook class "
        f"(E7 — no mixin bases): {offenders}"
    )


def test_e7_predicate_bites_on_a_mixin_overlay() -> None:
    # Anti-vacuity: a class with a *Mixin* base MUST be flagged; a plain
    # OverlayBase subclass MUST NOT.
    class _Mixin:
        pass

    class _Bad(_Mixin, OverlayBase):
        pass

    class _Good(OverlayBase):
        pass

    class _OwnReviewHooks(ReviewHooks):
        pass

    class _GoodWithHooks(_OwnReviewHooks, OverlayBase):
        pass

    assert _has_mixin_base(_Bad)
    assert not _has_mixin_base(_Good)
    assert not _has_mixin_base(_GoodWithHooks)
