from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.core.gates.merge_approval_gate import assert_merge_approved
from teatree.core.merge.errors import MergeAwaitingError, MergePreconditionError
from teatree.utils.pr_ref import PrRef
from tests._overlay_hooks import stub_overlay

_REF = PrRef("o/r", 7, "gitlab")
_HEAD = "a" * 40


@dataclass
class _MergeApproval:
    decided: set[str] = field(default_factory=set)
    asked: list[tuple[PrRef, str]] = field(default_factory=list)

    def assert_approved(self, ref: PrRef, head: str) -> None:
        self.asked.append((ref, head))
        if head not in self.decided:
            msg = f"waiting for an approval at {head[:8]}"
            raise MergeAwaitingError(msg)


def _overlays(*approvals: _MergeApproval | None) -> dict[str, SimpleNamespace]:
    return {f"o{n}": stub_overlay(merge_approval=a) for n, a in enumerate(approvals)}


def _merge(*approvals: _MergeApproval | None) -> None:
    with patch("teatree.core.overlay_loader.get_all_overlays", return_value=_overlays(*approvals)):
        assert_merge_approved(_REF, _HEAD)


def test_an_overlays_merge_approval_holds_the_merge_until_the_head_is_approved() -> None:
    approval = _MergeApproval()

    with pytest.raises(MergeAwaitingError, match="waiting for an approval"):
        _merge(None, approval)
    approval.decided.add(_HEAD)
    _merge(None, approval)

    assert approval.asked == [(_REF, _HEAD), (_REF, _HEAD)]


def test_no_overlay_asking_for_a_merge_approval_leaves_the_merge_to_the_other_gates() -> None:
    _merge(None, None)


def test_an_unreadable_overlay_registry_refuses_the_merge() -> None:
    with (
        patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("no registry")),
        pytest.raises(MergePreconditionError),
    ):
        assert_merge_approved(_REF, _HEAD)
