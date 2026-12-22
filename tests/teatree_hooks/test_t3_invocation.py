from pathlib import Path

import pytest

from hooks.scripts.t3_invocation import overlay_cli_group
from tests.teatree_core.gates._retired_core_registry import (
    SUCCESSOR_ENTRY,
    SUCCESSOR_OVERLAY,
    seeded_overlay_registry,
    successor_registered_core_retired,
)


def test_an_explicit_running_overlay_uses_its_cli_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_OVERLAY_NAME", "t3-successor")
    assert overlay_cli_group() == "successor"


def test_a_retired_core_leaves_the_registered_successor_as_the_hook_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    monkeypatch.setattr("hooks.scripts.t3_invocation.hook_checkout_root", lambda: tmp_path)
    with successor_registered_core_retired():
        assert overlay_cli_group() == SUCCESSOR_OVERLAY


def test_a_lone_registered_overlay_is_the_hook_group(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    monkeypatch.setattr("hooks.scripts.t3_invocation.hook_checkout_root", lambda: tmp_path)
    with seeded_overlay_registry({SUCCESSOR_OVERLAY: SUCCESSOR_ENTRY}):
        assert overlay_cli_group() == SUCCESSOR_OVERLAY


def test_a_checkout_that_declares_one_overlay_keeps_its_cli_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    (tmp_path / "pyproject.toml").write_text(
        '[project.entry-points."teatree.overlays"]\nt3-declared = "pkg.overlay:Overlay"\n', encoding="utf-8"
    )
    monkeypatch.setattr("hooks.scripts.t3_invocation.hook_checkout_root", lambda: tmp_path)
    monkeypatch.setattr("hooks.scripts.t3_invocation.read_cold_setting_status", lambda _key: ({}, "ok"))
    assert overlay_cli_group() == "declared"


def test_a_checkout_that_declares_no_overlay_has_no_cli_group_from_an_empty_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'core'\n", encoding="utf-8")
    monkeypatch.setattr("hooks.scripts.t3_invocation.hook_checkout_root", lambda: tmp_path)
    monkeypatch.setattr("hooks.scripts.t3_invocation.read_cold_setting_status", lambda _key: ({}, "ok"))
    assert overlay_cli_group() is None


def test_an_unreadable_registry_does_not_guess_core(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    monkeypatch.setattr("hooks.scripts.t3_invocation.read_cold_setting_status", lambda _key: (None, "unreadable"))
    assert overlay_cli_group() is None
