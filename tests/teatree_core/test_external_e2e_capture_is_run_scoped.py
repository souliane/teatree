"""The external e2e CLI releases its specs checkout claim whether the run passes, fails or never starts."""

# test-path: cross-cutting — actual command and checkout lifetime.

import os
from pathlib import Path

import pytest

from teatree import paths
from teatree.core import overlay_loader
from teatree.core.management.commands import _e2e_specs_checkout as checkouts
from tests._external_e2e_capture import CaptureCommand, Invocation, OfflineOverlay, make_command


@pytest.fixture
def capture_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CaptureCommand:
    # Normal fixture isolation; real Git cannot inherit a pre-commit caller's index.
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setitem(vars(paths), "DATA_DIR", tmp_path / "data")
    harness = make_command(tmp_path)
    # Register one concrete overlay instance. Its real inherited
    # collector is neither patched nor replaced; only external setup is offline.
    monkeypatch.setitem(overlay_loader._discover_overlays(), "example", OfflineOverlay(harness.upstream))
    return harness


@pytest.mark.parametrize("code", [0, 7])
def test_checkout_lease_is_released_when_this_invocation_finishes(capture_cli: CaptureCommand, code: int) -> None:
    run = capture_cli.run("finished", Invocation(code=code))

    assert run.code == code
    assert not checkouts.is_locked(capture_cli.root / "data/e2e-specs", "specs", "main"), (
        "an MCP process must release this run's checkout claim on success and failure"
    )


def test_failed_specs_preparation_releases_the_invocations_checkout_claim(
    capture_cli: CaptureCommand,
) -> None:
    failed = capture_cli.run("missing-ref", Invocation(ref="absent"))

    assert failed.code != 0
    assert not failed.observation_path.exists()
    assert not checkouts.is_locked(capture_cli.root / "data/e2e-specs", "specs", "absent")
