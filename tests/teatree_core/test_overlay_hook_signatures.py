"""An overlay's hook override accepts every parameter the base forwards (the check ty cannot make: its override rule is off)."""

import pytest

from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_all_overlays
from tests._overlay_hooks import overlay_signature_violations


class _Overlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return []

    def get_provision_steps(self, worktree):
        return []


class _DropsAKeywordOnlyParameter(_Overlay):
    def validate_pr(self, title: str, description: str):
        return {"errors": [], "warnings": []}


class _DropsAPositionalSlot(_Overlay):
    def get_provision_steps(self):
        return []


class _AbsorbsWhatItDoesNotName(_Overlay):
    def validate_pr(self, title: str, description: str, **kwargs):
        return {"errors": [], "warnings": []}


class _RenamesAPositionalParameter(_Overlay):
    def get_provision_steps(self, ticket_worktree):
        return []


def test_every_registered_overlay_honours_the_base_hook_signatures() -> None:
    registered = get_all_overlays()

    assert registered
    for name, overlay in registered.items():
        assert overlay_signature_violations(type(overlay)) == [], name


@pytest.mark.parametrize(
    ("overlay_cls", "culprit"),
    [(_DropsAKeywordOnlyParameter, "validate_pr"), (_DropsAPositionalSlot, "get_provision_steps")],
)
def test_an_override_that_cannot_receive_a_forwarded_parameter_is_flagged(overlay_cls: type, culprit: str) -> None:
    violations = overlay_signature_violations(overlay_cls)

    assert [violation for violation in violations if f".{culprit}()" in violation]


@pytest.mark.parametrize("overlay_cls", [_AbsorbsWhatItDoesNotName, _RenamesAPositionalParameter])
def test_a_renamed_positional_or_an_absorbing_override_conforms(overlay_cls: type) -> None:
    assert overlay_signature_violations(overlay_cls) == []
