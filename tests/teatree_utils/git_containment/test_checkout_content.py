"""Where runs write the checkouts, a role of the control plane refuses to start what a checkout names."""

import sysconfig
from pathlib import Path

import pytest

from teatree.utils.git_containment.checkout_content import (
    CheckoutContentRefusedError,
    checkout_content_refusal,
    installed_roots,
    refuse_checkout_content,
)
from tests._control_plane import enter_control_plane


def test_where_the_checkouts_are_contained_starting_their_tooling_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enter_control_plane(monkeypatch)

    assert checkout_content_refusal("the e2e suite").startswith("the e2e suite runs what the checkout names")
    with pytest.raises(CheckoutContentRefusedError, match="control-plane role"):
        refuse_checkout_content("the e2e suite")


def test_where_no_run_writes_the_checkouts_nothing_is_refused() -> None:
    assert checkout_content_refusal("the e2e suite") == ""
    refuse_checkout_content("the e2e suite")


def test_the_interpreters_own_package_directories_are_installed_locations() -> None:
    roots = installed_roots()

    assert Path(sysconfig.get_paths()["purelib"]) in roots
    assert Path(sysconfig.get_paths()["platlib"]) in roots
